from __future__ import unicode_literals

import base64
import contextlib
import hashlib
import json
import os
import pickle
import shutil
import subprocess
import tempfile
import warnings
from copy import deepcopy
from decimal import Decimal
from unittest import TestCase, skipUnless

import requests
from django.template import Context, Template
from mock import MagicMock, Mock, patch
from payments import FraudStatus, PaymentStatus, PurchasedItem, RedirectNeeded

from payments_payu.provider import (
    REQUEST_TIMEOUT,
    PaymentErrorForm,
    PaymentProcessor,
    PayuApiError,
    PayuCardTokenNotDeletedError,
    PayuProvider,
    PayuRefundRejectedError,
    PayuUnavailableError,
    add_extra_data,
    add_new_status,
)

SECRET = "123abc"
SECOND_KEY = "123abc"
POS_ID = "123abc"
VARIANT = "wallet"

PROCESS_DATA = {
    "name": "John Doe",
    "number": "371449635398431",
    "expiration_0": "5",
    "expiration_1": "2020",
    "cvv2": "1234",
}

# Realistic wallet token shapes - the provider validates these fields before
# forwarding the token to PayU.
APPLE_PAY_TOKEN = json.dumps(
    {
        "version": "EC_v1",
        "data": "encrypted-payment-data",
        "signature": "test-signature",
        "header": {
            "publicKeyHash": "test-public-key-hash",
            "ephemeralPublicKey": "test-ephemeral-key",
            "transactionId": "test-transaction-id",
        },
    }
)
GOOGLE_PAY_TOKEN = json.dumps(
    {
        "protocolVersion": "ECv2",
        "signature": "test-signature",
        "intermediateSigningKey": {"signedKey": "key", "signatures": ["sig"]},
        "signedMessage": "test-signed-message",
    }
)


class JSONEquals(str):
    def __init__(self, json):
        self.json = json

    def __eq__(self, other):
        return self.json == json.loads(other)


class PaymentQuerySet(Mock):
    __payments = {}

    def create(self, **kwargs):
        if kwargs:
            raise NotImplementedError(f"arguments not supported yet: {kwargs}")
        id_ = max(self.__payments) + 1 if self.__payments else 1
        self.__payments[id_] = {}
        payment = Payment()
        payment.id = id_
        payment.save()
        return payment

    def get(self, *args, **kwargs):
        if args or kwargs:
            return self.filter(*args, **kwargs).get()
        payment = Payment()
        (payment_fields,) = self.__payments.values()
        for payment_field_name, payment_field_value in payment_fields.items():
            setattr(payment, payment_field_name, deepcopy(payment_field_value))
        return payment

    def filter(self, *args, pk=None, **kwargs):
        if args or kwargs:
            raise NotImplementedError(f"arguments not supported yet: {args}, {kwargs}")
        if pk is not None:
            return PaymentQuerySet(
                {pk_: payment for pk_, payment in self.__payments.items() if pk_ == pk}
            )
        return self

    def select_for_update(self, *args, **kwargs):
        return self

    def update(self, **kwargs):
        for payment in self.__payments.values():
            for field_name, field_value in kwargs.items():
                if not any(
                    field.name == field_name
                    for field in Payment._meta.get_fields(
                        include_parents=True, include_hidden=True
                    )
                ):
                    raise NotImplementedError(
                        f"updating unknown field not supported yet: {field_name}"
                    )
                payment[field_name] = deepcopy(field_value)

    def delete(self):
        self.__payments.clear()


class Payment(Mock):
    UNSET = object()

    objects = PaymentQuerySet()

    id = 1
    description = "payment"
    currency = "USD"
    delivery = Decimal(10)
    status = PaymentStatus.WAITING
    fraud_status = FraudStatus.UNKNOWN
    tax = Decimal(10)
    total = Decimal(220)
    billing_first_name = "Foo"
    billing_last_name = "Bar"
    billing_email = "foo@bar.com"
    captured_amount = Decimal(0)
    variant = VARIANT
    transaction_id = None
    message = ""
    customer_ip_address = "123"
    token = "bar_token"
    extra_data = json.dumps(
        {
            "links": {
                "approval_url": None,
                "capture": {"href": "http://capture.com"},
                "refund": {"href": "http://refund.com"},
                "execute": {"href": "http://execute.com"},
            }
        }
    )

    @property
    def pk(self):
        return self.id

    def change_fraud_status(self, status, message="", commit=True):
        self.fraud_status = status
        self.message = message
        if commit:
            self.save()

    def change_status(self, status, message=""):
        self.status = status
        self.message = message
        self.save(update_fields=["status", "message"])

    def get_failure_url(self):
        return "http://cancel.com"

    def get_process_url(self):
        return "/process_url/token"

    def get_payment_url(self):
        return "/payment/token"

    def get_purchased_items(self):
        return [
            PurchasedItem(
                name="foo", quantity=10, price=Decimal("20"), currency="USD", sku="bar"
            )
        ]

    def get_success_url(self):
        return "http://foo_succ.com"

    def get_renew_token(self):
        return self.token

    renew_token_invalidated = False

    def invalidate_renew_token(self):
        self.renew_token_invalidated = True
        self.token = None

    def set_renew_token(
        self,
        token,
        card_expire_year=None,
        card_expire_month=None,
        card_masked_number=None,
        automatic_renewal=UNSET,
        renewal_triggered_by=UNSET,
    ):
        self.token = token
        self.card_expire_year = card_expire_year
        self.card_expire_month = card_expire_month
        self.card_masked_number = card_masked_number
        self.automatic_renewal = automatic_renewal
        self.renewal_triggered_by = renewal_triggered_by

    def save(self, *args, update_fields=None, **kwargs):
        if args or kwargs:
            raise NotImplementedError(f"arguments not supported yet: {args}, {kwargs}")
        if update_fields is None:
            update_fields = {
                field.name
                for field in self._meta.get_fields(
                    include_parents=True, include_hidden=True
                )
            }
        Payment.objects.filter(pk=self.pk).update(
            **{field: getattr(self, field) for field in update_fields}
        )

    def refresh_from_db(self, *args, fields=None, **kwargs):
        if args or kwargs:
            raise NotImplementedError(f"arguments not supported yet: {args}, {kwargs}")
        payment_from_db = Payment.objects.get(pk=self.pk)
        refresh_fields = self._meta.get_fields(
            include_parents=True, include_hidden=True
        )
        if fields is not None:
            refresh_fields = [field for field in refresh_fields if field.name in fields]
        for field in refresh_fields:
            field_value_from_db = getattr(payment_from_db, field.name)
            setattr(self, field.name, field_value_from_db)

    class Meta(Mock):
        def get_fields(self, include_parents=True, include_hidden=False):
            fields = []
            for field_name in {
                "id",
                "description",
                "currency",
                "delivery",
                "status",
                "fraud_status",
                "tax",
                "total",
                "billing_first_name",
                "billing_last_name",
                "billing_email",
                "captured_amount",
                "variant",
                "transaction_id",
                "message",
                "customer_ip_address",
                "token",
                "extra_data",
            }:
                field = Mock()
                field.name = field_name
                fields.append(field)
            return tuple(fields)

    _meta = Meta()


class TestPayuProvider(TestCase):
    urls = "myapp.test_urls"

    def setUp(self):
        Payment.objects.delete()
        self.payment = Payment.objects.create()

    def assert_no_package_warnings(self, caught_warnings):
        """Fail on warnings from this package or its tests only.

        Third-party warnings leak into catch_warnings(record=True) - e.g.
        mock emits a DeprecationWarning on Python 3.14 - and are not this
        package's concern.
        """
        relevant = [w for w in caught_warnings if "site-packages" not in w.filename]
        self.assertFalse([str(w.message) for w in relevant])

    def set_up_provider(self, recurring, express, **kwargs):
        with patch("requests.post") as mocked_post:
            data = MagicMock()
            data = '{"access_token": "test_access_token"}'
            json.loads(data)
            post = MagicMock()
            post.text = data
            post.status_code = 200
            mocked_post.return_value = post
            self.provider = PayuProvider(
                client_secret=SECRET,
                second_key=SECOND_KEY,
                pos_id=POS_ID,
                base_payu_url="http://mock.url/",
                recurring_payments=recurring,
                express_payments=express,
                **kwargs,
            )
            # The access token is fetched lazily; prime it like a first API call.
            self.provider.get_token_headers()

    def test_redirect_to_recurring_payment(self):
        """Test that if the payment recurrence is set, the user is redirected to renew payment form"""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        form = self.provider.get_form(payment=self.payment)
        self.assertEqual(form.__class__.__name__, "RenewPaymentForm")
        self.assertEqual(form.action, "https://example.com/process_url/token")
        self.assertEqual(self.payment.status, PaymentStatus.WAITING)
        self.assertEqual(self.payment.captured_amount, Decimal("0"))

    def test_redirect_payu(self):
        self.set_up_provider(
            True, False, get_refund_description=lambda payment, amount: "test"
        )
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = '{"redirectUri": "test_redirect_uri", "status": {"statusCode": "SUCCESS"}, "orderId": 123}'
            post.status_code = 200
            mocked_post.return_value = post
            with self.assertRaises(RedirectNeeded) as context:
                self.provider.get_form(payment=self.payment)
            self.assertEqual(context.exception.args[0], "test_redirect_uri")

    def test_redirect_payu_store_token(self):
        self.set_up_provider(
            True, False, get_refund_description=lambda payment, amount: "test"
        )
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = json.dumps(
                {
                    "redirectUri": "test_redirect_uri",
                    "status": {"statusCode": "SUCCESS"},
                    "orderId": 123,
                    "payMethods": {
                        "payMethod": {
                            "value": 1211,
                            "card": {
                                "expirationYear": 2021,
                                "expirationMonth": 1,
                                "number": "1234xxx",
                            },
                        }
                    },
                }
            )
            post.status_code = 200
            mocked_post.return_value = post
            with self.assertRaises(RedirectNeeded) as context:
                self.provider.get_form(payment=self.payment)
            self.assertEqual(context.exception.args[0], "test_redirect_uri")
            self.assertEqual(self.payment.token, 1211)
            self.assertEqual(self.payment.card_expire_year, 2021)
            self.assertEqual(self.payment.card_expire_month, 1)
            self.assertEqual(self.payment.card_masked_number, "1234xxx")
            self.assertEqual(self.payment.automatic_renewal, Payment.UNSET)
            self.assertEqual(self.payment.renewal_triggered_by, "task")

    def test_redirect_payu_unknown_status(self):
        self.set_up_provider(
            True, False, get_refund_description=lambda payment, amount: "test"
        )
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post_text = {
                "redirectUri": "test_redirect_uri",
                "status": {"statusCode": "FOO", "codeLiteral": "Foo code"},
                "orderId": 123,
            }
            post.text = json.dumps(post_text)
            post.status_code = 200
            mocked_post.return_value = post
            with self.assertRaises(RedirectNeeded) as context:
                self.provider.get_form(payment=self.payment)
            self.assertEqual(context.exception.args[0], "http://cancel.com")

            mocked_post.assert_called_once_with(
                "http://mock.url/api/v2_1/orders/",
                allow_redirects=False,
                data=JSONEquals(
                    {
                        "buyer": {
                            "email": "foo@bar.com",
                            "language": "en",
                            "lastName": "Bar",
                            "firstName": "Foo",
                            "phone": None,
                        },
                        "description": "payment",
                        "totalAmount": 22000,
                        "merchantPosId": "123abc",
                        "customerIp": "123",
                        "notifyUrl": "https://example.com/process_url/token",
                        "extOrderId": "bar_token",
                        "products": [
                            {
                                "currency": "USD",
                                "name": "foo",
                                "quantity": 10,
                                "unitPrice": 2000,
                                "subUnit": 100,
                            }
                        ],
                        "continueUrl": "http://foo_succ.com",
                        "currencyCode": "USD",
                    },
                ),
                headers={
                    "Authorization": "Bearer test_access_token",
                    "Content-Type": "application/json",
                },
                timeout=REQUEST_TIMEOUT,
            )

    def test_redirect_payu_bussiness_error(self):
        self.set_up_provider(
            True, False, get_refund_description=lambda payment, amount: "test"
        )
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post_text = {
                "redirectUri": "test_redirect_uri",
                "status": {"statusCode": "BUSINESS_ERROR", "codeLiteral": "Foo code"},
                "orderId": 123,
            }
            post.text = json.dumps(post_text)
            post.status_code = 200
            mocked_post.return_value = post
            with self.assertLogs("payments_payu.provider", level="WARNING") as logs:
                with self.assertRaises(RedirectNeeded) as context:
                    self.provider.get_form(payment=self.payment)
            self.assertEqual(context.exception.args[0], "http://cancel.com")
            self.assertEqual(self.payment.fraud_status, FraudStatus.REJECT)
            # PayU's antifraud verdict is a business outcome, not our error: a
            # warning without traceback keeps it out of error trackers.
            self.assertEqual([r.levelname for r in logs.records], ["WARNING"])
            self.assertIsNone(logs.records[0].exc_info)

    def test_redirect_payu_duplicate_order(self):
        self.set_up_provider(
            True, False, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.status = PaymentStatus.CONFIRMED
        self.payment.save()
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post_text = {
                "redirectUri": "test_redirect_uri",
                "status": {
                    "statusCode": "ERROR_ORDER_NOT_UNIQUE",
                    "codeLiteral": "Foo code",
                },
                "orderId": 123,
            }
            post.text = json.dumps(post_text)
            post.status_code = 200
            mocked_post.return_value = post
            with self.assertRaises(RedirectNeeded) as context:
                self.provider.get_form(payment=self.payment)
            self.assertEqual(context.exception.args[0], "")
            self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)

    def test_redirect_payu_confirmed_payment_other_error(self):
        """A duplicate create_order on a CONFIRMED payment must not demote it.

        PayU may reject a re-submitted order with any of several status codes
        (single-use widget token expired, antifraud, generic BUSINESS_ERROR,
        plain ERROR, ...) - not just ERROR_ORDER_NOT_UNIQUE. Whatever the
        rejection reason, if our payment is already CONFIRMED (typically via
        an asynchronous PayU webhook), we must keep the CONFIRMED state.
        """
        self.set_up_provider(
            True, False, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.status = PaymentStatus.CONFIRMED
        self.payment.save()
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post_text = {
                "redirectUri": "test_redirect_uri",
                "status": {
                    "statusCode": "ERROR_VALUE_INVALID",
                    "codeLiteral": "Foo code",
                },
                "orderId": 123,
            }
            post.text = json.dumps(post_text)
            post.status_code = 200
            mocked_post.return_value = post
            with self.assertRaises(RedirectNeeded) as context:
                self.provider.get_form(payment=self.payment)
            self.assertEqual(context.exception.args[0], "")
            self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)

    def test_redirect_payu_stale_confirmed_payment_not_demoted(self):
        """A CONFIRMED database row protects against a stale in-memory demote.

        The race seen in production: request A's create_order succeeds and the
        PayU webhook confirms the payment on a parallel request, while request
        B still holds the instance it loaded *before* that confirmation
        committed. B's duplicate create_order is rejected by PayU (single-use
        token, ERROR_VALUE_INVALID/INVALID_TOKEN); with only an in-memory
        status check B would demote the captured payment to ERROR and drop the
        renew token. The database row is CONFIRMED, so both must be kept.
        """
        self.set_up_provider(
            True, False, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.save()
        self.assertEqual(self.payment.status, PaymentStatus.WAITING)
        Payment.objects.filter(pk=self.payment.pk).update(
            status=PaymentStatus.CONFIRMED
        )
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post_text = {
                "status": {
                    "statusCode": "ERROR_VALUE_INVALID",
                    "code": "8342",
                    "codeLiteral": "INVALID_TOKEN",
                    "statusDesc": "Invalid or expired token",
                },
                "orderId": 123,
            }
            post.text = json.dumps(post_text)
            post.status_code = 200
            mocked_post.return_value = post
            with self.assertRaises(RedirectNeeded) as context:
                self.provider.get_form(payment=self.payment)
            self.assertEqual(context.exception.args[0], "")
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertEqual(
            Payment.objects.get(pk=self.payment.pk).status, PaymentStatus.CONFIRMED
        )
        self.assertIs(self.payment.renew_token_invalidated, False)

    def test_redirect_payu_confirmed_payment_business_error(self):
        """A BUSINESS_ERROR on a CONFIRMED payment must not demote it.

        BUSINESS_ERROR has a side effect of setting fraud_status=REJECT, but
        that must not also flip a CONFIRMED payment to ERROR.
        """
        self.set_up_provider(
            True, False, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.status = PaymentStatus.CONFIRMED
        self.payment.save()
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post_text = {
                "redirectUri": "test_redirect_uri",
                "status": {"statusCode": "BUSINESS_ERROR", "codeLiteral": "Foo code"},
                "orderId": 123,
            }
            post.text = json.dumps(post_text)
            post.status_code = 200
            mocked_post.return_value = post
            with self.assertRaises(RedirectNeeded) as context:
                self.provider.get_form(payment=self.payment)
            self.assertEqual(context.exception.args[0], "")
            self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
            self.assertEqual(self.payment.fraud_status, FraudStatus.REJECT)

    def test_redirect_payu_confirmed_payment_no_status_in_response(self):
        """Even a malformed PayU response must not demote a CONFIRMED payment."""
        self.set_up_provider(
            True, False, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.status = PaymentStatus.CONFIRMED
        self.payment.save()
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = json.dumps({"redirectUri": "test_redirect_uri", "orderId": 123})
            post.status_code = 200
            mocked_post.return_value = post
            with self.assertRaises(RedirectNeeded) as context:
                self.provider.get_form(payment=self.payment)
            self.assertEqual(context.exception.args[0], "")
            self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)

    def test_redirect_payu_no_status_code(self):
        self.set_up_provider(
            True, False, get_refund_description=lambda payment, amount: "test"
        )
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post_text = {
                "redirectUri": "test_redirect_uri",
                "orderId": 123,
            }
            post.text = json.dumps(post_text)
            post.status_code = 200
            mocked_post.return_value = post
            with self.assertRaises(RedirectNeeded) as context:
                self.provider.get_form(payment=self.payment)
            self.assertEqual(context.exception.args[0], "http://cancel.com")

            mocked_post.assert_called_once_with(
                "http://mock.url/api/v2_1/orders/",
                allow_redirects=False,
                data=JSONEquals(
                    {
                        "buyer": {
                            "email": "foo@bar.com",
                            "language": "en",
                            "lastName": "Bar",
                            "firstName": "Foo",
                            "phone": None,
                        },
                        "description": "payment",
                        "totalAmount": 22000,
                        "merchantPosId": "123abc",
                        "customerIp": "123",
                        "notifyUrl": "https://example.com/process_url/token",
                        "extOrderId": "bar_token",
                        "products": [
                            {
                                "currency": "USD",
                                "name": "foo",
                                "quantity": 10,
                                "unitPrice": 2000,
                                "subUnit": 100,
                            }
                        ],
                        "continueUrl": "http://foo_succ.com",
                        "currencyCode": "USD",
                    },
                ),
                headers={
                    "Authorization": "Bearer test_access_token",
                    "Content-Type": "application/json",
                },
                timeout=REQUEST_TIMEOUT,
            )

    def test_redirect_payu_unauthorized_status(self):
        self.set_up_provider(
            True, False, get_refund_description=lambda payment, amount: "test"
        )
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = json.dumps(
                {
                    "redirectUri": "test_redirect_uri",
                    "status": {"statusCode": "UNAUTHORIZED"},
                    "orderId": 123,
                }
            )
            post.status_code = 200
            mocked_post.return_value = post
            with self.assertRaises(PayuApiError) as context:
                self.provider.get_form(payment=self.payment)
            self.assertEqual(
                context.exception.args[0],
                "Unable to regain authorization token "
                "{'redirectUri': 'test_redirect_uri', 'status': {'statusCode': 'UNAUTHORIZED'}, 'orderId': 123}",
            )

            mocked_post.assert_called_with(
                "http://mock.url/pl/standard/user/oauth/authorize",
                data={
                    "grant_type": "client_credentials",
                    "client_id": "123abc",
                    "client_secret": "123abc",
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=REQUEST_TIMEOUT,
            )

    def test_redirect_payu_unauthorized_error(self):
        self.set_up_provider(
            True, False, get_refund_description=lambda payment, amount: "test"
        )

        with patch("requests.post") as mocked_post:
            mocked_post.return_value = MagicMock(
                status_code=401,
                text='{"error": "invalid_token", "error_description": "Access token expired"}',
            )

            with self.assertRaisesRegex(
                PayuApiError,
                r"^Unable to regain authorization token "
                r"\{'error': 'invalid_token', 'error_description': 'Access token expired'}$",
            ):
                self.provider.get_form(payment=self.payment)

        mocked_post.assert_called_with(
            "http://mock.url/pl/standard/user/oauth/authorize",
            data={
                "grant_type": "client_credentials",
                "client_id": "123abc",
                "client_secret": "123abc",
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=REQUEST_TIMEOUT,
        )

    def test_redirect_payu_integer_status_error(self):
        """PayU gateway-level failures answer with a plain integer status
        ('{"status": 500}') instead of the usual status dict. That must fail
        the payment gracefully (ERROR + redirect to the failure page), not
        crash with TypeError: argument of type 'int' is not iterable."""
        self.set_up_provider(
            True, False, get_refund_description=lambda payment, amount: "test"
        )
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = '{"status": 500, "error_description": "Internal Server Error"}'
            post.status_code = 500
            mocked_post.return_value = post
            with self.assertRaises(RedirectNeeded) as context:
                self.provider.get_form(payment=self.payment)
            self.assertEqual(context.exception.args[0], "http://cancel.com")
            self.assertEqual(self.payment.status, PaymentStatus.ERROR)

    def test_redirect_payu_error_without_code_literal(self):
        """Error statuses are not guaranteed to carry codeLiteral; logging the
        failure must not die with KeyError inside the except block."""
        self.set_up_provider(
            True, False, get_refund_description=lambda payment, amount: "test"
        )
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = json.dumps(
                {
                    "status": {
                        "statusCode": "ERROR_VALUE_INVALID",
                        "statusDesc": "Order fields are invalid",
                    }
                }
            )
            post.status_code = 400
            mocked_post.return_value = post
            with self.assertRaises(RedirectNeeded) as context:
                self.provider.get_form(payment=self.payment)
            self.assertEqual(context.exception.args[0], "http://cancel.com")
            self.assertEqual(self.payment.status, PaymentStatus.ERROR)

    def test_post_request_non_json_response_raises_payu_api_error(self):
        """A gateway HTML error page (502 from a proxy) is not JSON; surface
        it as PayuApiError instead of a raw JSONDecodeError."""
        self.set_up_provider(
            True, False, get_refund_description=lambda payment, amount: "test"
        )
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = "<html><body>502 Bad Gateway</body></html>"
            post.status_code = 502
            mocked_post.return_value = post
            with self.assertRaisesRegex(
                PayuApiError, r"Non-JSON response from PayU: HTTP 502"
            ):
                self.provider.get_form(payment=self.payment)

    def test_get_access_token_trusted_merchant(self):
        self.set_up_provider(
            True, False, get_refund_description=lambda payment, amount: "test"
        )
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = json.dumps(
                {
                    "redirectUri": "test_redirect_uri",
                    "token_type": "test_token_type",
                    "access_token": "test_access_token",
                }
            )
            post.status_code = 200
            mocked_post.return_value = post
            token = self.provider.get_access_token(
                "123abc", "123abc", "trusted_merchant", "foo@bar.com", 123
            )
            self.assertEqual(token, "test_access_token")

            mocked_post.assert_called_with(
                "http://mock.url/pl/standard/user/oauth/authorize",
                data={
                    "grant_type": "trusted_merchant",
                    "client_id": "123abc",
                    "client_secret": "123abc",
                    "email": "foo@bar.com",
                    "ext_customer_id": 123,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=REQUEST_TIMEOUT,
            )

    def test_redirect_cvv_form(self):
        """Test redirection to CVV form if requested by PayU"""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = json.dumps(
                {
                    "redirectUri": "test_redirect_uri",
                    "status": {"statusCode": "WARNING_CONTINUE_CVV"},
                    "orderId": 123,
                }
            )
            post.status_code = 200
            mocked_post.return_value = post
            redirect = self.provider.process_data(payment=self.payment, request=post)
            self.assertEqual(redirect.__class__.__name__, "HttpResponseRedirect")
            self.assertEqual(redirect.url, "/payment/token")

            mocked_post.assert_called_once_with(
                "http://mock.url/api/v2_1/orders/",
                allow_redirects=False,
                data=JSONEquals(
                    {
                        "products": [
                            {
                                "currency": "USD",
                                "quantity": 10,
                                "name": "foo",
                                "unitPrice": 2000,
                                "subUnit": 100,
                            }
                        ],
                        "extOrderId": "bar_token",
                        "buyer": {
                            "phone": None,
                            "email": "foo@bar.com",
                            "lastName": "Bar",
                            "language": "en",
                            "firstName": "Foo",
                        },
                        "merchantPosId": "123abc",
                        "notifyUrl": "https://example.com/process_url/token",
                        "payMethods": {
                            "payMethod": {"value": "bar_token", "type": "CARD_TOKEN"}
                        },
                        "totalAmount": 22000,
                        "continueUrl": "http://foo_succ.com",
                        "customerIp": "123",
                        "description": "payment",
                        "recurring": "STANDARD",
                        "currencyCode": "USD",
                    },
                ),
                headers={
                    "Authorization": "Bearer test_access_token",
                    "Content-Type": "application/json",
                },
                timeout=REQUEST_TIMEOUT,
            )

    def test_showing_cvv_form(self):
        """Test redirection to CVV form if requested by PayU"""
        self.set_up_provider(
            True,
            True,
            get_refund_description=lambda payment, amount: "test",
            get_buyer_language=lambda payment: "cs",
        )
        self.payment.extra_data = json.dumps({"cvv_url": "foo_url"})
        self.provider.payu_shop_name = "<script> alert('foo')</script>"  # XSS test
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = json.dumps(
                {
                    "redirectUri": "http://test_redirect_uri.com/",
                    "status": {"statusCode": "SUCCESS"},
                    "orderId": 123,
                },
            )
            post.status_code = 200
            mocked_post.return_value = post
            form = self.provider.get_form(payment=self.payment)
            self.assertEqual(form.__class__.__name__, "WidgetPaymentForm")

            template = Template("{{form.as_p}}")
            rendered_html = template.render(Context({"form": form}))
            self.assertIn("payu-widget", rendered_html)
            self.assertIn("https://example.com/process_url/token", rendered_html)
            self.assertIn("cvv-url='foo_url'", rendered_html)
            self.assertIn(
                "shop-name='&lt;script&gt; alert(&#x27;foo&#x27;)&lt;/script&gt;'",
                rendered_html,
            )
            self.assertIn(
                "</script>", rendered_html
            )  # Test, that escaping works correctly
            self.assertIn("customer-language='cs'", rendered_html)

    def test_payment_error_form_html_not_escaped(self):
        """Test that the payment error form renders its html unescaped.

        HtmlOutputField.render must return a safe string: a plain str gets
        autoescaped when the form is rendered in a template on Django 5.x,
        showing literal "<br/><strong>..." to the user.
        """
        from django.utils.safestring import SafeString

        from payments_payu.provider import PaymentErrorForm

        form = PaymentErrorForm()
        rendered_widget = form.fields["script"].widget.render("script", None)
        self.assertIsInstance(rendered_widget, SafeString)

        template = Template("{{form.as_p}}")
        rendered_html = template.render(Context({"form": form}))
        self.assertIn("<strong>This payment is already being processed.", rendered_html)
        self.assertNotIn("&lt;strong&gt;", rendered_html)

    def test_redirect_3ds_form(self):
        """Test redirection to 3DS page if requested by PayU"""
        self.set_up_provider(
            True, False, get_refund_description=lambda payment, amount: "test"
        )
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = json.dumps(
                {
                    "redirectUri": "test_redirect_uri",
                    "status": {"statusCode": "WARNING_CONTINUE_3DS"},
                    "orderId": 123,
                }
            )
            post.status_code = 200
            mocked_post.return_value = post
            with self.assertRaises(RedirectNeeded) as context:
                self.provider.get_form(payment=self.payment)
            mocked_post.assert_called_once_with(
                "http://mock.url/api/v2_1/orders/",
                allow_redirects=False,
                data=JSONEquals(
                    {
                        "merchantPosId": "123abc",
                        "continueUrl": "http://foo_succ.com",
                        "buyer": {
                            "lastName": "Bar",
                            "phone": None,
                            "email": "foo@bar.com",
                            "firstName": "Foo",
                            "language": "en",
                        },
                        "description": "payment",
                        "notifyUrl": "https://example.com/process_url/token",
                        "totalAmount": 22000,
                        "currencyCode": "USD",
                        "extOrderId": "bar_token",
                        "products": [
                            {
                                "name": "foo",
                                "quantity": 10,
                                "subUnit": 100,
                                "currency": "USD",
                                "unitPrice": 2000,
                            }
                        ],
                        "customerIp": "123",
                    },
                ),
                headers={
                    "Authorization": "Bearer test_access_token",
                    "Content-Type": "application/json",
                },
                timeout=REQUEST_TIMEOUT,
            )
            self.assertEqual(context.exception.args[0], "test_redirect_uri")

    def test_payu_renew_form(self):
        """Test showing PayU card form"""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        transaction_id = "1234"
        data = MagicMock()
        data.return_value = {
            "id": transaction_id,
            "token_type": "test_token_type",
            "access_token": "test_access_token",
            "links": [{"rel": "approval_url", "href": "http://approval_url.com"}],
        }
        post = MagicMock()
        post.json = data
        post.status_code = 200
        form = self.provider.get_form(payment=self.payment)
        self.assertEqual(form.__class__.__name__, "RenewPaymentForm")
        self.assertEqual(form.action, "https://example.com/process_url/token")
        self.assertEqual(self.payment.status, PaymentStatus.WAITING)
        self.assertEqual(self.payment.captured_amount, Decimal("0"))

    def test_payu_widget_form(self):
        """Test showing PayU card widget"""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.token = None
        transaction_id = "1234"
        data = MagicMock()
        data.return_value = {
            "id": transaction_id,
            "token_type": "test_token_type",
            "access_token": "test_access_token",
            "links": [{"rel": "approval_url", "href": "http://approval_url.com"}],
        }
        post = MagicMock()
        post.json = data
        post.status_code = 200
        form = self.provider.get_form(payment=self.payment)
        self.assertEqual(form.__class__.__name__, "WidgetPaymentForm")
        self.assertTrue("payu-widget" in form.fields["script"].widget.render("a", "b"))
        self.assertTrue(
            "https://example.com/process_url/token"
            in form.fields["script"].widget.render("a", "b")
        )
        self.assertEqual(self.payment.status, PaymentStatus.WAITING)
        self.assertEqual(self.payment.captured_amount, Decimal("0"))
        self.assertNotIn(
            "google-pay-button", form.fields["script"].widget.render("a", "b")
        )

    def test_widget_callback_uses_fetch_not_jquery(self):
        """The widget's success callback must not depend on jQuery.

        cardSuccess used $.post, so a host page without jQuery got
        "ReferenceError: $ is not defined" the moment the buyer confirmed
        their card: the token POST never fired and the payment silently
        died. It now posts with fetch, like the Google Pay path.
        """
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.token = None
        form = self.provider.get_form(payment=self.payment)
        html = form.fields["script"].widget.render("a", "b")

        self.assertNotIn("$.post", html)
        self.assertNotIn("$data", html)
        self.assertIn("fetch(", html)
        # form-encoded: process_data() reads request.POST["value"] and routes
        # an application/json body to the notification handler instead
        self.assertIn("application/x-www-form-urlencoded", html)
        self.assertIn("https://example.com/process_url/token", html)
        # the CVV callback keeps its plain redirect
        self.assertIn('window.location.href="http://foo_succ.com"', html)

    @skipUnless(shutil.which("node"), "node is not available")
    def test_widget_callback_js_behaviour(self):
        """Execute the generated callbacks, don't just grep them.

        The JS lives in Python string literals, so a normal test run never
        runs it: the jQuery dependency that broke card payments for hosts
        without jQuery sat here unexecuted for years. The Node harness
        evaluates the inline scripts in a context that deliberately has no
        jQuery and drives cardSuccess/cvvSuccess through their paths.
        """
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.token = None
        form = self.provider.get_form(payment=self.payment)
        html = form.fields["script"].widget.render("a", "b")

        with tempfile.NamedTemporaryFile("w", suffix=".html") as rendered:
            rendered.write(html)
            rendered.flush()
            result = subprocess.run(
                [
                    "node",
                    os.path.join(
                        os.path.dirname(__file__), "js", "widget_callbacks.mjs"
                    ),
                    rendered.name,
                ],
                capture_output=True,
                text=True,
                check=False,
            )

        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def test_payu_widget_form_google_pay(self):
        """Test that the Google Pay button is rendered in the express form"""
        self.set_up_provider(
            True,
            True,
            get_refund_description=lambda payment, amount: "test",
            google_pay={
                "merchant_id": "test_merchant_id",
                "merchant_name": "Test shop",
            },
        )
        self.payment.token = None
        form = self.provider.get_form(payment=self.payment)
        self.assertEqual(form.__class__.__name__, "WidgetPaymentForm")
        html = form.fields["script"].widget.render("a", "b")
        self.assertIn("payu-widget", html)
        self.assertIn("google-pay-button", html)
        self.assertIn("https://pay.google.com/gp/p/js/pay.js", html)
        self.assertIn('"environment": "PRODUCTION"', html)
        self.assertIn('"gateway_merchant_id": "123abc"', html)
        self.assertIn('"merchantId": "test_merchant_id"', html)
        self.assertIn('"merchantName": "Test shop"', html)
        self.assertIn('"total": "220.00"', html)
        self.assertIn('"currency": "USD"', html)
        self.assertIn("https://example.com/process_url/token", html)

    def test_payu_widget_form_google_pay_button_radius(self):
        """Test that a configured button radius reaches the Google Pay config"""
        self.set_up_provider(
            True,
            True,
            get_refund_description=lambda payment, amount: "test",
            google_pay={"merchant_id": "test_merchant_id", "button_radius": 22},
        )
        self.payment.token = None
        form = self.provider.get_form(payment=self.payment)
        html = form.fields["script"].widget.render("a", "b")
        self.assertIn('"button_radius": 22', html)

    def test_payu_widget_form_google_pay_button_color(self):
        """Test that a configured button color reaches the Google Pay config

        Google's brand guidelines require the white button on dark backgrounds.
        """
        self.set_up_provider(
            True,
            True,
            get_refund_description=lambda payment, amount: "test",
            google_pay={"merchant_id": "test_merchant_id", "button_color": "white"},
        )
        self.payment.token = None
        form = self.provider.get_form(payment=self.payment)
        html = form.fields["script"].widget.render("a", "b")
        self.assertIn('"button_color": "white"', html)
        self.assertIn("buttonOptions.buttonColor = cfg.button_color", html)

    def test_payu_widget_form_google_pay_reinit_guards(self):
        """Test the re-injection guards: skip double init, init without onload"""
        self.set_up_provider(
            True,
            True,
            get_refund_description=lambda payment, amount: "test",
            google_pay={"merchant_id": "test_merchant_id"},
        )
        self.payment.token = None
        form = self.provider.get_form(payment=self.payment)
        html = form.fields["script"].widget.render("a", "b")
        self.assertIn("container.hasChildNodes()", html)
        self.assertIn("window.google && window.google.payments", html)
        self.assertIn('"button_radius": null', html)
        self.assertIn('"button_color": null', html)

    def test_payu_widget_form_google_pay_sandbox(self):
        """Test that the Google Pay button uses TEST environment on sandbox"""
        self.set_up_provider(
            True,
            True,
            get_refund_description=lambda payment, amount: "test",
            google_pay={"merchant_id": "test_merchant_id"},
            sandbox=True,
        )
        self.payment.token = None
        form = self.provider.get_form(payment=self.payment)
        html = form.fields["script"].widget.render("a", "b")
        self.assertIn('"environment": "TEST"', html)

    def test_payu_widget_form_google_pay_not_on_cvv(self):
        """Test that the Google Pay button is not rendered on the CVV form"""
        self.set_up_provider(
            True,
            True,
            get_refund_description=lambda payment, amount: "test",
            google_pay={"merchant_id": "test_merchant_id"},
        )
        self.payment.token = None
        self.payment.extra_data = json.dumps({"cvv_url": "http://cvv.url"})
        form = self.provider.get_form(payment=self.payment)
        html = form.fields["script"].widget.render("a", "b")
        self.assertIn("payu-widget", html)
        self.assertNotIn("google-pay-button", html)

    def test_process_google_pay(self):
        """Test processing a Google Pay token callback with recurring FIRST"""
        self.set_up_provider(
            True,
            True,
            get_refund_description=lambda payment, amount: "test",
            google_pay={"merchant_id": "test_merchant_id"},
        )
        self.payment.token = None
        google_pay_token = GOOGLE_PAY_TOKEN
        mocked_request = MagicMock()
        mocked_request.POST = {"google_pay_token": google_pay_token}
        mocked_request.META = {}
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = '{"status": {"statusCode": "SUCCESS"}, "orderId": 123}'
            post.status_code = 200
            mocked_post.return_value = post
            response = self.provider.process_data(
                payment=self.payment, request=mocked_request
            )
            self.assertEqual(response.__class__.__name__, "HttpResponse")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, b"http://foo_succ.com")
            mocked_post.assert_called_once_with(
                "http://mock.url/api/v2_1/orders/",
                allow_redirects=False,
                data=JSONEquals(
                    {
                        "recurring": "FIRST",
                        "customerIp": "123",
                        "totalAmount": 22000,
                        "description": "payment",
                        "extOrderId": None,
                        "products": [
                            {
                                "name": "foo",
                                "subUnit": 100,
                                "currency": "USD",
                                "unitPrice": 2000,
                                "quantity": 10,
                            }
                        ],
                        "continueUrl": "http://foo_succ.com",
                        "merchantPosId": "123abc",
                        "currencyCode": "USD",
                        "payMethods": {
                            "payMethod": {
                                "type": "PBL",
                                "value": "ap",
                                "authorizationCode": base64.b64encode(
                                    google_pay_token.encode("utf-8")
                                ).decode("ascii"),
                            }
                        },
                        "buyer": {
                            "firstName": "Foo",
                            "email": "foo@bar.com",
                            "language": "en",
                            "phone": None,
                            "lastName": "Bar",
                        },
                        "notifyUrl": "https://example.com/process_url/token",
                    }
                ),
                headers={
                    "Authorization": "Bearer test_access_token",
                    "Content-Type": "application/json",
                },
                timeout=REQUEST_TIMEOUT,
            )
        self.assertEqual(self.payment.status, PaymentStatus.WAITING)
        self.assertEqual(self.payment.captured_amount, Decimal("0"))

    def test_process_google_pay_non_recurring(self):
        """Test that a one-off Google Pay order is sent without recurring"""
        self.set_up_provider(
            False,
            True,
            get_refund_description=lambda payment, amount: "test",
            google_pay={"merchant_id": "test_merchant_id"},
        )
        self.payment.token = None
        google_pay_token = GOOGLE_PAY_TOKEN
        mocked_request = MagicMock()
        mocked_request.POST = {"google_pay_token": google_pay_token}
        mocked_request.META = {}
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = '{"status": {"statusCode": "SUCCESS"}, "orderId": 123}'
            post.status_code = 200
            mocked_post.return_value = post
            response = self.provider.process_data(
                payment=self.payment, request=mocked_request
            )
            self.assertEqual(response.status_code, 200)
            sent_data = json.loads(mocked_post.call_args[1]["data"])
            self.assertNotIn("recurring", sent_data)
            self.assertEqual(
                sent_data["payMethods"]["payMethod"],
                {
                    "type": "PBL",
                    "value": "ap",
                    "authorizationCode": base64.b64encode(
                        google_pay_token.encode("utf-8")
                    ).decode("ascii"),
                },
            )

    def test_process_google_pay_3ds(self):
        """Test that a Google Pay order requiring 3DS returns the redirect URL"""
        self.set_up_provider(
            True,
            True,
            get_refund_description=lambda payment, amount: "test",
            google_pay={"merchant_id": "test_merchant_id"},
        )
        self.payment.token = None
        mocked_request = MagicMock()
        mocked_request.POST = {"google_pay_token": GOOGLE_PAY_TOKEN}
        mocked_request.META = {}
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = json.dumps(
                {
                    "redirectUri": "test_redirect_uri",
                    "status": {"statusCode": "WARNING_CONTINUE_3DS"},
                    "orderId": 123,
                }
            )
            post.status_code = 200
            mocked_post.return_value = post
            response = self.provider.process_data(
                payment=self.payment, request=mocked_request
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, b"test_redirect_uri")
        self.assertEqual(
            json.loads(self.payment.extra_data)["3ds_url"], "test_redirect_uri"
        )

    def test_process_google_pay_stores_multi_use_token(self):
        """Test that a multi-use card token from a Google Pay order is stored"""
        self.set_up_provider(
            True,
            True,
            get_refund_description=lambda payment, amount: "test",
            google_pay={"merchant_id": "test_merchant_id"},
        )
        self.payment.token = None
        mocked_request = MagicMock()
        mocked_request.POST = {"google_pay_token": GOOGLE_PAY_TOKEN}
        mocked_request.META = {}
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = json.dumps(
                {
                    "status": {"statusCode": "SUCCESS"},
                    "orderId": 123,
                    "payMethods": {
                        "payMethod": {
                            "value": "TOKC_MULTI_USE",
                            "card": {
                                "expirationYear": 2031,
                                "expirationMonth": 6,
                                "number": "1234xxx",
                            },
                        }
                    },
                }
            )
            post.status_code = 200
            mocked_post.return_value = post
            self.provider.process_data(payment=self.payment, request=mocked_request)
        self.assertEqual(self.payment.token, "TOKC_MULTI_USE")
        self.assertEqual(self.payment.card_expire_year, 2031)
        self.assertEqual(self.payment.card_expire_month, 6)
        self.assertEqual(self.payment.card_masked_number, "1234xxx")
        self.assertEqual(self.payment.renewal_triggered_by, "task")

    def test_process_google_pay_paymethod_echo_not_stored(self):
        """Test that a pay method echo without card data is not stored as a renew token"""
        self.set_up_provider(
            True,
            True,
            get_refund_description=lambda payment, amount: "test",
            google_pay={"merchant_id": "test_merchant_id"},
        )
        self.payment.token = None
        mocked_request = MagicMock()
        mocked_request.POST = {"google_pay_token": GOOGLE_PAY_TOKEN}
        mocked_request.META = {}
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = json.dumps(
                {
                    "status": {"statusCode": "SUCCESS"},
                    "orderId": 123,
                    "payMethods": {"payMethod": {"value": "ap", "type": "PBL"}},
                }
            )
            post.status_code = 200
            mocked_post.return_value = post
            self.provider.process_data(payment=self.payment, request=mocked_request)
        self.assertIsNone(self.payment.token)

    def test_payu_widget_form_apple_pay(self):
        """Test that the Apple Pay button is rendered in the express form"""
        self.set_up_provider(
            True,
            True,
            get_refund_description=lambda payment, amount: "test",
            apple_pay={
                "merchant_id": "merchant.com.test",
                "merchant_name": "Test shop",
                "country_code": "CZ",
            },
        )
        self.payment.token = None
        form = self.provider.get_form(payment=self.payment)
        html = form.fields["script"].widget.render("a", "b")
        self.assertIn("payu-widget", html)
        self.assertIn("apple-pay-button", html)
        self.assertIn("ApplePaySession", html)
        self.assertIn('"country_code": "CZ"', html)
        self.assertIn('"label": "Test shop"', html)
        self.assertIn('"total": "220.00"', html)
        self.assertIn('"currency": "USD"', html)
        self.assertIn("https://example.com/process_url/token", html)
        # PayU decrypts token.paymentData (its data/signature/header/version),
        # not the whole ApplePayPaymentToken wrapper.
        self.assertIn("JSON.stringify(event.payment.token.paymentData)", html)

    def test_payu_widget_form_apple_pay_not_on_cvv(self):
        """Test that the Apple Pay button is not rendered on the CVV form"""
        self.set_up_provider(
            True,
            True,
            get_refund_description=lambda payment, amount: "test",
            apple_pay={"merchant_id": "merchant.com.test"},
        )
        self.payment.token = None
        self.payment.extra_data = json.dumps({"cvv_url": "http://cvv.url"})
        form = self.provider.get_form(payment=self.payment)
        html = form.fields["script"].widget.render("a", "b")
        self.assertIn("payu-widget", html)
        self.assertNotIn("apple-pay-button", html)

    def post_apple_pay_validation_url(self, validation_url):
        """Send the browser's merchant validation request; return (response, post mock)"""
        self.set_up_provider(
            True,
            True,
            get_refund_description=lambda payment, amount: "test",
            apple_pay={
                "merchant_id": "merchant.com.test",
                "merchant_name": "Test shop",
                "certificate": ("/tmp/cert.pem", "/tmp/key.pem"),
            },
        )
        mocked_request = MagicMock()
        mocked_request.POST = {"apple_pay_validation_url": validation_url}
        mocked_request.META = {}
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.json.return_value = {"merchantSessionIdentifier": "abc"}
            mocked_post.return_value = post
            response = self.provider.process_data(
                payment=self.payment, request=mocked_request
            )
        return response, mocked_post

    def test_apple_pay_merchant_validation(self):
        """Test that merchant validation POSTs to Apple with the identity cert"""
        response, mocked_post = self.post_apple_pay_validation_url(
            "https://apple-pay-gateway.apple.com/paymentservices/paymentSession"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertEqual(
            json.loads(response.content), {"merchantSessionIdentifier": "abc"}
        )
        mocked_post.assert_called_once_with(
            "https://apple-pay-gateway.apple.com/paymentservices/paymentSession",
            json={
                "merchantIdentifier": "merchant.com.test",
                "displayName": "Test shop",
                "initiative": "web",
                "initiativeContext": "example.com",
            },
            cert=("/tmp/cert.pem", "/tmp/key.pem"),
            timeout=REQUEST_TIMEOUT,
            allow_redirects=False,
        )

    def test_apple_pay_merchant_validation_apple_gateway_hosts(self):
        """Test that every Apple Pay gateway host is accepted for validation"""
        for host in (
            "apple-pay-gateway.apple.com",
            "cn-apple-pay-gateway.apple.com",
            "apple-pay-gateway-cert.apple.com",
            "cn-apple-pay-gateway-cert.apple.com",
            "apple-pay-gateway-nc-pod5.apple.com",
            "apple-pay-gateway-pr-pod1.apple.com",
            "cn-apple-pay-gateway-sh-pod1.apple.com",
        ):
            with self.subTest(host=host):
                url = f"https://{host}/paymentservices/startSession"
                response, mocked_post = self.post_apple_pay_validation_url(url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(mocked_post.call_args.args, (url,))

    def test_apple_pay_merchant_validation_refuses_other_urls(self):
        """Test that the identity cert is never sent outside Apple's gateways

        The validation URL comes from the browser, so anyone with a payment
        token could otherwise make the server POST to any URL with the
        merchant certificate and read the response back.
        """
        for url in (
            "https://apple.example/validate",
            "http://169.254.169.254/latest/meta-data/",
            "http://apple-pay-gateway.apple.com/paymentservices/paymentSession",
            "https://apple-pay-gateway.apple.com:8443/paymentservices/",
            "https://apple-pay-gateway.apple.com.evil.example/",
            "https://apple-pay-gateway.apple.com@evil.example/",
            # urllib reads the host after "@", urllib3 (requests) before "\"
            "https://evil.example\\@apple-pay-gateway.apple.com/",
            "https://www.apple.com/",
            "https://apple-pay-gateway.apple.com",
            "",
        ):
            with self.subTest(url=url):
                with self.assertLogs("payments_payu.provider", level="WARNING"):
                    response, mocked_post = self.post_apple_pay_validation_url(url)
                self.assertEqual(response.status_code, 400)
                mocked_post.assert_not_called()

    def test_process_apple_pay(self):
        """Test processing an Apple Pay token callback with recurring FIRST"""
        self.set_up_provider(
            True,
            True,
            get_refund_description=lambda payment, amount: "test",
            apple_pay={"merchant_id": "merchant.com.test"},
        )
        self.payment.token = None
        apple_pay_token = APPLE_PAY_TOKEN
        mocked_request = MagicMock()
        mocked_request.POST = {"apple_pay_token": apple_pay_token}
        mocked_request.META = {}
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = '{"status": {"statusCode": "SUCCESS"}, "orderId": 123}'
            post.status_code = 200
            mocked_post.return_value = post
            response = self.provider.process_data(
                payment=self.payment, request=mocked_request
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, b"http://foo_succ.com")
            sent_data = json.loads(mocked_post.call_args[1]["data"])
            self.assertEqual(sent_data["recurring"], "FIRST")
            self.assertEqual(
                sent_data["payMethods"]["payMethod"],
                {
                    "type": "PBL",
                    "value": "jp",
                    "authorizationCode": base64.b64encode(
                        apple_pay_token.encode("utf-8")
                    ).decode("ascii"),
                },
            )

    def test_process_apple_pay_non_recurring(self):
        """Test that a one-off Apple Pay order is sent without recurring"""
        self.set_up_provider(
            False,
            True,
            get_refund_description=lambda payment, amount: "test",
            apple_pay={"merchant_id": "merchant.com.test"},
        )
        self.payment.token = None
        mocked_request = MagicMock()
        mocked_request.POST = {"apple_pay_token": APPLE_PAY_TOKEN}
        mocked_request.META = {}
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = '{"status": {"statusCode": "SUCCESS"}, "orderId": 123}'
            post.status_code = 200
            mocked_post.return_value = post
            self.provider.process_data(payment=self.payment, request=mocked_request)
            sent_data = json.loads(mocked_post.call_args[1]["data"])
            self.assertNotIn("recurring", sent_data)
            self.assertEqual(sent_data["payMethods"]["payMethod"]["value"], "jp")

    def test_process_apple_pay_card_on_file(self):
        """With card_on_file, an Apple Pay order uses cardOnFile=FIRST, not recurring."""
        self.set_up_provider(
            True,
            True,
            get_refund_description=lambda payment, amount: "test",
            apple_pay={"merchant_id": "merchant.com.test"},
            card_on_file=True,
        )
        self.payment.token = None
        mocked_request = MagicMock()
        mocked_request.POST = {"apple_pay_token": APPLE_PAY_TOKEN}
        mocked_request.META = {}
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = '{"status": {"statusCode": "SUCCESS"}, "orderId": 123}'
            post.status_code = 200
            mocked_post.return_value = post
            self.provider.process_data(payment=self.payment, request=mocked_request)
            sent_data = json.loads(mocked_post.call_args[1]["data"])
            self.assertEqual(sent_data["cardOnFile"], "FIRST")
            self.assertNotIn("recurring", sent_data)
            self.assertEqual(sent_data["payMethods"]["payMethod"]["value"], "jp")

    def test_process_apple_pay_malformed_token(self):
        """A malformed Apple Pay token fails fast without calling PayU.

        A token missing its cryptographic parts (e.g. the whole
        ApplePayPaymentToken wrapper sent instead of its paymentData) would
        only fail after the PayU round trip with a vague APPLE_PAY_CLIENT_ERROR.
        """
        self.set_up_provider(
            True,
            True,
            get_refund_description=lambda payment, amount: "test",
            apple_pay={"merchant_id": "merchant.com.test"},
        )
        self.payment.token = None
        mocked_request = MagicMock()
        mocked_request.POST = {"apple_pay_token": '{"paymentData": {"data": "x"}}'}
        mocked_request.META = {}
        with patch("requests.post") as mocked_post:
            with self.assertLogs("payments_payu.provider", level="ERROR") as logs:
                response = self.provider.process_data(
                    payment=self.payment, request=mocked_request
                )
        mocked_post.assert_not_called()
        self.assertEqual(self.payment.status, PaymentStatus.ERROR)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"http://cancel.com")
        self.assertIn("version, data, signature, header", logs.output[0])
        self.assertEqual(
            json.loads(self.payment.extra_data)["status"],
            {
                "statusCode": "ERROR_WALLET_TOKEN_MALFORMED",
                "wallet": "Apple Pay",
                "missing": ["version", "data", "signature", "header"],
            },
        )

    def test_process_google_pay_non_json_token(self):
        """A Google Pay token that is not JSON fails fast without calling PayU."""
        self.set_up_provider(
            True,
            True,
            get_refund_description=lambda payment, amount: "test",
            google_pay={"merchant_id": "test_merchant_id"},
        )
        self.payment.token = None
        mocked_request = MagicMock()
        mocked_request.POST = {"google_pay_token": "garbage"}
        mocked_request.META = {}
        with patch("requests.post") as mocked_post:
            with self.assertLogs("payments_payu.provider", level="ERROR") as logs:
                response = self.provider.process_data(
                    payment=self.payment, request=mocked_request
                )
        mocked_post.assert_not_called()
        self.assertEqual(self.payment.status, PaymentStatus.ERROR)
        self.assertEqual(response.content, b"http://cancel.com")
        self.assertIn("protocolVersion, signature, signedMessage", logs.output[0])

    def test_process_apple_pay_logs_token_metadata(self):
        """The Apple Pay publicKeyHash is logged for certificate diagnostics."""
        self.set_up_provider(
            True,
            True,
            get_refund_description=lambda payment, amount: "test",
            apple_pay={"merchant_id": "merchant.com.test"},
        )
        self.payment.token = None
        mocked_request = MagicMock()
        mocked_request.POST = {"apple_pay_token": APPLE_PAY_TOKEN}
        mocked_request.META = {}
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = '{"status": {"statusCode": "SUCCESS"}, "orderId": 123}'
            post.status_code = 200
            mocked_post.return_value = post
            with self.assertLogs("payments_payu.provider", level="INFO") as logs:
                self.provider.process_data(payment=self.payment, request=mocked_request)
        self.assertTrue(
            any(
                "Apple Pay token for payment" in line
                and "version=EC_v1" in line
                and "publicKeyHash=test-public-key-hash" in line
                for line in logs.output
            ),
            logs.output,
        )

    def test_process_google_pay_logs_token_metadata(self):
        """The Google Pay protocolVersion is logged for diagnostics."""
        self.set_up_provider(
            True,
            True,
            get_refund_description=lambda payment, amount: "test",
            google_pay={"merchant_id": "test_merchant_id"},
        )
        self.payment.token = None
        mocked_request = MagicMock()
        mocked_request.POST = {"google_pay_token": GOOGLE_PAY_TOKEN}
        mocked_request.META = {}
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = '{"status": {"statusCode": "SUCCESS"}, "orderId": 123}'
            post.status_code = 200
            mocked_post.return_value = post
            with self.assertLogs("payments_payu.provider", level="INFO") as logs:
                self.provider.process_data(payment=self.payment, request=mocked_request)
        self.assertTrue(
            any(
                "Google Pay token for payment" in line
                and "protocolVersion=ECv2" in line
                for line in logs.output
            ),
            logs.output,
        )

    def test_process_google_pay_card_on_file(self):
        """With card_on_file, a Google Pay order uses cardOnFile=FIRST, not recurring."""
        self.set_up_provider(
            True,
            True,
            get_refund_description=lambda payment, amount: "test",
            google_pay={"merchant_id": "test_merchant_id"},
            card_on_file=True,
        )
        self.payment.token = None
        mocked_request = MagicMock()
        mocked_request.POST = {"google_pay_token": GOOGLE_PAY_TOKEN}
        mocked_request.META = {}
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = '{"status": {"statusCode": "SUCCESS"}, "orderId": 123}'
            post.status_code = 200
            mocked_post.return_value = post
            self.provider.process_data(payment=self.payment, request=mocked_request)
            sent_data = json.loads(mocked_post.call_args[1]["data"])
            self.assertEqual(sent_data["cardOnFile"], "FIRST")
            self.assertNotIn("recurring", sent_data)
            self.assertEqual(sent_data["payMethods"]["payMethod"]["value"], "ap")

    def test_payu_widget_form_google_pay_without_merchant_id(self):
        """Google Pay in TEST mode needs no merchant_id; merchantId is then omitted."""
        self.set_up_provider(
            True,
            True,
            get_refund_description=lambda payment, amount: "test",
            google_pay={"merchant_name": "Test shop"},
        )
        self.payment.token = None
        form = self.provider.get_form(payment=self.payment)
        html = form.fields["script"].widget.render("a", "b")
        self.assertIn("google-pay-button", html)
        self.assertIn('"merchantName": "Test shop"', html)
        self.assertNotIn("merchantId", html)

    def test_process_notification(self):
        """Test processing PayU notification"""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        mocked_request = MagicMock()
        mocked_request.body = json.dumps({"order": {"status": "COMPLETED"}}).encode(
            "utf8"
        )
        mocked_request.META = {
            "CONTENT_TYPE": "application/json",
            "HTTP_OPENPAYU_SIGNATURE": "signature=a12fbd21c48e69bedee18edf042b816c;algorithm=MD5",
        }
        mocked_request.status_code = 200
        ret_val = self.provider.process_data(
            payment=self.payment, request=mocked_request
        )
        self.assertEqual(ret_val.__class__.__name__, "HttpResponse")
        self.assertEqual(ret_val.status_code, 200)
        self.assertEqual(ret_val.content, b"ok")
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertEqual(self.payment.captured_amount, Decimal("0"))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertEqual(self.payment.captured_amount, Decimal("0"))

    def test_process_notification_cancelled(self):
        """Test processing PayU cancelled notification"""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.transaction_id = "123"
        self.payment.save()
        mocked_request = MagicMock()
        mocked_request.body = json.dumps(
            {
                "order": dict(
                    self.provider.get_processor(self.payment).as_json(),
                    orderId=self.payment.transaction_id,
                    orderCreateDate="2012-12-31T12:00:00",
                    status="CANCELED",
                )
            }
        ).encode("utf8")
        mocked_request.META = {
            "CONTENT_TYPE": "application/json",
            "HTTP_OPENPAYU_SIGNATURE": "signature=f376048898aa0c629d1f64317ce13736;algorithm=MD5",
        }
        mocked_request.status_code = 200

        ret_val = self.provider.process_data(
            payment=self.payment, request=mocked_request
        )

        self.assertEqual(ret_val.__class__.__name__, "HttpResponse")
        self.assertEqual(ret_val.status_code, 200)
        self.assertEqual(ret_val.content, b"ok")
        self.assertEqual(self.payment.status, PaymentStatus.REJECTED)
        self.assertEqual(self.payment.captured_amount, Decimal("0"))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.REJECTED)
        self.assertEqual(self.payment.captured_amount, Decimal("0"))

    def test_process_notification_does_not_demote_confirmed(self):
        """A stale CANCELED notification must not demote a CONFIRMED payment.

        PayU can deliver duplicate/out-of-order callbacks; a CANCELED arriving
        after COMPLETED must not clobber a real capture. The notification is
        acked (200 "ok") so PayU stops retrying, but the status stays CONFIRMED.
        """
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.transaction_id = "123"
        self.payment.change_status(PaymentStatus.CONFIRMED)
        self.payment.save()
        mocked_request = MagicMock()
        mocked_request.body = json.dumps(
            {
                "order": dict(
                    self.provider.get_processor(self.payment).as_json(),
                    orderId=self.payment.transaction_id,
                    orderCreateDate="2012-12-31T12:00:00",
                    status="CANCELED",
                )
            }
        ).encode("utf8")
        mocked_request.META = {
            "CONTENT_TYPE": "application/json",
            "HTTP_OPENPAYU_SIGNATURE": "signature=f376048898aa0c629d1f64317ce13736;algorithm=MD5",
        }
        mocked_request.status_code = 200

        ret_val = self.provider.process_data(
            payment=self.payment, request=mocked_request
        )

        self.assertEqual(ret_val.__class__.__name__, "HttpResponse")
        self.assertEqual(ret_val.status_code, 200)
        self.assertEqual(ret_val.content, b"ok")
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)

    def test_process_notification_pending_moves_waiting_to_input(self):
        """A PENDING notification on an unconfirmed payment applies normally.

        The demote guard must only protect CONFIRMED payments - an ordinary
        in-flight status change (PENDING -> input, no rejection detail to
        store) still goes through.
        """
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.transaction_id = "123"
        self.payment.save()
        body = json.dumps(
            {
                "order": dict(
                    self.provider.get_processor(self.payment).as_json(),
                    orderId=self.payment.transaction_id,
                    orderCreateDate="2012-12-31T12:00:00",
                    status="PENDING",
                )
            }
        ).encode("utf8")
        signature = hashlib.md5(body + SECOND_KEY.encode("utf8")).hexdigest()
        mocked_request = MagicMock()
        mocked_request.body = body
        mocked_request.META = {
            "CONTENT_TYPE": "application/json",
            "HTTP_OPENPAYU_SIGNATURE": f"signature={signature};algorithm=MD5",
        }
        mocked_request.status_code = 200

        ret_val = self.provider.process_data(
            payment=self.payment, request=mocked_request
        )

        self.assertEqual(ret_val.status_code, 200)
        self.assertEqual(ret_val.content, b"ok")
        self.assertEqual(self.payment.status, PaymentStatus.INPUT)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.INPUT)

    def test_process_notification_stale_instance_does_not_demote_confirmed(self):
        """A CONFIRMED database row wins over a stale in-memory instance.

        The notification view can hold an instance loaded before a parallel
        request's confirmation committed: the instance still shows WAITING
        while the database row is CONFIRMED. A CANCELED notification processed
        through that stale instance used to demote the captured payment - the
        guard must check the database, not the instance.
        """
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.transaction_id = "123"
        self.payment.save()
        Payment.objects.filter(pk=self.payment.pk).update(
            status=PaymentStatus.CONFIRMED
        )
        self.assertEqual(self.payment.status, PaymentStatus.WAITING)
        mocked_request = MagicMock()
        mocked_request.body = json.dumps(
            {
                "order": dict(
                    self.provider.get_processor(self.payment).as_json(),
                    orderId=self.payment.transaction_id,
                    orderCreateDate="2012-12-31T12:00:00",
                    status="CANCELED",
                )
            }
        ).encode("utf8")
        mocked_request.META = {
            "CONTENT_TYPE": "application/json",
            "HTTP_OPENPAYU_SIGNATURE": "signature=f376048898aa0c629d1f64317ce13736;algorithm=MD5",
        }
        mocked_request.status_code = 200

        ret_val = self.provider.process_data(
            payment=self.payment, request=mocked_request
        )

        self.assertEqual(ret_val.__class__.__name__, "HttpResponse")
        self.assertEqual(ret_val.status_code, 200)
        self.assertEqual(ret_val.content, b"ok")
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)

    def test_process_notification_does_not_demote_confirmed_to_input(self):
        """A late PENDING notification must not move a CONFIRMED payment back.

        Regression test for out-of-order delivery (issue #18): PENDING /
        WAITING_FOR_CONFIRMATION map to INPUT, and a stale one arriving after
        COMPLETED used to drag a paid order back to "input".
        """
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.transaction_id = "123"
        self.payment.change_status(PaymentStatus.CONFIRMED)
        self.payment.save()
        mocked_request = MagicMock()
        mocked_request.body = json.dumps(
            {
                "order": dict(
                    self.provider.get_processor(self.payment).as_json(),
                    orderId=self.payment.transaction_id,
                    orderCreateDate="2012-12-31T12:00:00",
                    status="PENDING",
                )
            }
        ).encode("utf8")
        signature = hashlib.md5(
            mocked_request.body + SECOND_KEY.encode("utf8")
        ).hexdigest()
        mocked_request.META = {
            "CONTENT_TYPE": "application/json",
            "HTTP_OPENPAYU_SIGNATURE": "signature={};algorithm=MD5".format(signature),
        }
        mocked_request.status_code = 200

        ret_val = self.provider.process_data(
            payment=self.payment, request=mocked_request
        )

        self.assertEqual(ret_val.status_code, 200)
        self.assertEqual(ret_val.content, b"ok")
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)

    def test_process_notification_refund(self):
        """Test processing PayU refund notification"""
        self.payment.captured_amount = self.payment.total
        self.payment.change_status(PaymentStatus.CONFIRMED)
        self.payment.save()

        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        mocked_request = MagicMock()
        mocked_request.body = json.dumps(
            {
                "order": {"status": "COMPLETED"},
                "refund": {
                    "amount": "22000",
                    "currencyCode": "USD",
                    "status": "FINALIZED",
                    "reasonDescription": "BlenderKit refund",
                },
            }
        ).encode("utf8")
        mocked_request.META = {
            "CONTENT_TYPE": "application/json",
            "HTTP_OPENPAYU_SIGNATURE": "signature=dd8cdddaa98438e7a76f5e830395d7e8;algorithm=MD5",
        }
        mocked_request.status_code = 200
        ret_val = self.provider.process_data(
            payment=self.payment, request=mocked_request
        )
        self.assertEqual(ret_val.__class__.__name__, "HttpResponse")
        self.assertEqual(ret_val.status_code, 200)
        self.assertEqual(ret_val.content, b"ok")
        self.assertEqual(self.payment.status, PaymentStatus.REFUNDED)
        self.assertEqual(self.payment.total, Decimal(220))
        self.assertEqual(self.payment.captured_amount, Decimal(220))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.REFUNDED)
        self.assertEqual(self.payment.total, Decimal(220))
        self.assertEqual(self.payment.captured_amount, Decimal(220))

    def test_process_notification_partial_refund(self):
        """Test processing PayU partial refund notification"""
        self.payment.change_status(PaymentStatus.CONFIRMED)
        self.payment.total = 220
        self.payment.captured_amount = self.payment.total
        self.payment.save()
        self.payment.refresh_from_db()

        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        mocked_request = MagicMock()
        mocked_request.body = json.dumps(
            {
                "order": {"status": "COMPLETED"},
                "refund": {
                    "amount": "11000",
                    "currencyCode": "USD",
                    "status": "FINALIZED",
                    "reasonDescription": "BlenderKit refund",
                },
            }
        ).encode("utf8")
        mocked_request.META = {
            "CONTENT_TYPE": "application/json",
            "HTTP_OPENPAYU_SIGNATURE": "signature=6f1076d9d2fa7dc58a87f20f2c69ebf8;algorithm=MD5",
        }
        mocked_request.status_code = 200
        ret_val = self.provider.process_data(
            payment=self.payment, request=mocked_request
        )
        self.assertEqual(ret_val.__class__.__name__, "HttpResponse")
        self.assertEqual(ret_val.status_code, 200)
        self.assertEqual(ret_val.content, b"ok")
        self.assertEqual(self.payment.total, Decimal(220))
        self.assertEqual(self.payment.captured_amount, Decimal("110"))
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.total, Decimal(220))
        self.assertEqual(self.payment.captured_amount, Decimal("110"))
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)

    @staticmethod
    def _refund_notification(refund_id, amount):
        return {
            "orderId": "order-1",
            "refund": {
                "refundId": refund_id,
                "amount": amount,
                "currencyCode": "USD",
                "status": "FINALIZED",
                "reasonDescription": "refund",
            },
        }

    def _set_up_captured_payment(self):
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.captured_amount = Decimal(220)
        self.payment.change_status(PaymentStatus.CONFIRMED)
        self.payment.save()

    def test_process_notification_repeated_refund_is_applied_once(self):
        """PayU retries a refund notification until it gets "ok"."""
        self._set_up_captured_payment()
        notification = self._refund_notification("refund-1", "11000")

        self.assertEqual(self._notify(notification).content, b"ok")
        ret_val = self._notify(notification)

        self.assertEqual(ret_val.status_code, 200)
        self.assertEqual(ret_val.content, b"ok")
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.captured_amount, Decimal(110))
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)

    def test_process_notification_distinct_refunds_are_all_applied(self):
        self._set_up_captured_payment()

        self._notify(self._refund_notification("refund-1", "5000"))
        self._notify(self._refund_notification("refund-2", "5000"))

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.captured_amount, Decimal(120))

    def test_process_notification_late_completed_keeps_partial_refund(self):
        self._set_up_captured_payment()
        self._notify(self._refund_notification("refund-1", "11000"))

        ret_val = self._notify(
            {
                "order": {
                    "status": "COMPLETED",
                    "totalAmount": "22000",
                    "currencyCode": "USD",
                }
            }
        )

        self.assertEqual(ret_val.content, b"ok")
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.captured_amount, Decimal(110))
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)

    def test_process_notification_late_completed_keeps_refunded_status(self):
        self._set_up_captured_payment()
        self._notify(self._refund_notification("refund-1", "22000"))

        ret_val = self._notify(
            {
                "order": {
                    "status": "COMPLETED",
                    "totalAmount": "22000",
                    "currencyCode": "USD",
                }
            }
        )

        self.assertEqual(ret_val.content, b"ok")
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.REFUNDED)

    def test_process_notification_late_pending_keeps_refunded_status(self):
        self._set_up_captured_payment()
        self._notify(self._refund_notification("refund-1", "22000"))

        ret_val = self._notify({"order": {"status": "PENDING"}})

        self.assertEqual(ret_val.content, b"ok")
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.REFUNDED)

    def test_process_notification_refund_not_finalized(self):
        """Test processing PayU partial refund notification"""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        mocked_request = MagicMock()
        mocked_request.body = json.dumps(
            {
                "order": {"status": "COMPLETED"},
                "refund": {
                    "amount": "11000",
                    "currencyCode": "USD",
                    "status": "FOO",
                    "reasonDescription": "BlenderKit refund",
                },
            }
        ).encode("utf8")
        mocked_request.META = {
            "CONTENT_TYPE": "application/json",
            "HTTP_OPENPAYU_SIGNATURE": "signature=0af4d2830ed40ec2cea5249a172bf6d9;algorithm=MD5",
        }
        mocked_request.status_code = 200
        with self.assertRaisesRegex(PayuApiError, "Refund was not finalized"):
            self.provider.process_data(payment=self.payment, request=mocked_request)

    def test_process_notification_total_amount(self):
        """Test processing PayU notification if it captures correct amount"""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        mocked_request = MagicMock()
        mocked_request.body = json.dumps(
            {
                "order": {
                    "status": "COMPLETED",
                    "totalAmount": 200,
                    "currencyCode": "USD",
                }
            },
        ).encode("utf8")
        mocked_request.META = {
            "CONTENT_TYPE": "application/json",
            "HTTP_OPENPAYU_SIGNATURE": "signature=01a0e768ab1f762da4b955585aa4e59e;algorithm=MD5",
        }
        mocked_request.status_code = 200
        ret_val = self.provider.process_data(
            payment=self.payment, request=mocked_request
        )
        self.assertEqual(ret_val.__class__.__name__, "HttpResponse")
        self.assertEqual(ret_val.status_code, 200)
        self.assertEqual(ret_val.content, b"ok")
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertEqual(self.payment.captured_amount, Decimal("2"))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertEqual(self.payment.captured_amount, Decimal("2"))

    def test_process_notification_error(self):
        """Test processing PayU notification with wrong signature"""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        mocked_request = MagicMock()
        mocked_request.body = b"{}"
        mocked_request.META = {
            "CONTENT_TYPE": "application/json",
            "HTTP_OPENPAYU_SIGNATURE": "signature=foo;algorithm=MD5",
        }
        ret_val = self.provider.process_data(
            payment=self.payment, request=mocked_request
        )
        self.assertEqual(ret_val.__class__.__name__, "HttpResponse")
        self.assertEqual(ret_val.status_code, 500)
        self.assertEqual(ret_val.content, b"not ok")
        self.assertEqual(self.payment.status, PaymentStatus.WAITING)
        self.assertEqual(self.payment.captured_amount, Decimal("0"))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.WAITING)
        self.assertEqual(self.payment.captured_amount, Decimal("0"))

    def test_process_notification_error_malformed_post(self):
        """Test processing PayU notification with malformed POST"""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        mocked_request = MagicMock()
        mocked_request.body = b"{}"
        mocked_request.META = {"CONTENT_TYPE": "application/json"}
        with self.assertRaises(PayuApiError) as context:
            self.provider.process_data(payment=self.payment, request=mocked_request)
        self.assertEqual(context.exception.args[0], "Malformed POST")

    def test_process_first_renew(self):
        """Test processing first renew"""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.token = None
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = '{"status": {"statusCode": "SUCCESS"}, "orderId": 123}'
            post.status_code = 200
            mocked_post.POST = {"value": "renew_token"}
            mocked_post.return_value = post
            response = self.provider.process_data(
                payment=self.payment, request=mocked_post
            )
            self.assertEqual(response.__class__.__name__, "HttpResponse")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, b"http://foo_succ.com")
            mocked_post.assert_called_once_with(
                "http://mock.url/api/v2_1/orders/",
                allow_redirects=False,
                data=JSONEquals(
                    {
                        "recurring": "FIRST",
                        "customerIp": "123",
                        "totalAmount": 22000,
                        "description": "payment",
                        "extOrderId": None,
                        "products": [
                            {
                                "name": "foo",
                                "subUnit": 100,
                                "currency": "USD",
                                "unitPrice": 2000,
                                "quantity": 10,
                            }
                        ],
                        "continueUrl": "http://foo_succ.com",
                        "merchantPosId": "123abc",
                        "currencyCode": "USD",
                        "payMethods": {
                            "payMethod": {"value": "renew_token", "type": "CARD_TOKEN"}
                        },
                        "buyer": {
                            "firstName": "Foo",
                            "email": "foo@bar.com",
                            "language": "en",
                            "phone": None,
                            "lastName": "Bar",
                        },
                        "notifyUrl": "https://example.com/process_url/token",
                    }
                ),
                headers={
                    "Authorization": "Bearer test_access_token",
                    "Content-Type": "application/json",
                },
                timeout=REQUEST_TIMEOUT,
            )
        self.assertEqual(self.payment.status, PaymentStatus.WAITING)
        self.assertEqual(self.payment.captured_amount, Decimal("0"))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.WAITING)
        self.assertEqual(self.payment.captured_amount, Decimal("0"))

    def test_process_renew(self):
        """Test processing renew"""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = json.dumps(
                {
                    "redirectUri": "http://test_redirect_uri.com/",
                    "status": {"statusCode": "SUCCESS"},
                    "orderId": 123,
                }
            )
            post.status_code = 200
            mocked_post.return_value = post
            redirect = self.provider.process_data(
                payment=self.payment, request=mocked_post
            )
            self.assertEqual(redirect.__class__.__name__, "HttpResponseRedirect")
            self.assertEqual(redirect.url, "http://test_redirect_uri.com/")
            mocked_post.assert_called_once_with(
                "http://mock.url/api/v2_1/orders/",
                allow_redirects=False,
                data=JSONEquals(
                    {
                        "products": [
                            {
                                "currency": "USD",
                                "quantity": 10,
                                "name": "foo",
                                "unitPrice": 2000,
                                "subUnit": 100,
                            }
                        ],
                        "extOrderId": "bar_token",
                        "buyer": {
                            "phone": None,
                            "email": "foo@bar.com",
                            "lastName": "Bar",
                            "language": "en",
                            "firstName": "Foo",
                        },
                        "merchantPosId": "123abc",
                        "notifyUrl": "https://example.com/process_url/token",
                        "payMethods": {
                            "payMethod": {"value": "bar_token", "type": "CARD_TOKEN"}
                        },
                        "totalAmount": 22000,
                        "continueUrl": "http://foo_succ.com",
                        "customerIp": "123",
                        "description": "payment",
                        "recurring": "STANDARD",
                        "currencyCode": "USD",
                    },
                ),
                headers={
                    "Authorization": "Bearer test_access_token",
                    "Content-Type": "application/json",
                },
                timeout=REQUEST_TIMEOUT,
            )
        self.assertEqual(self.payment.status, PaymentStatus.WAITING)
        self.assertEqual(self.payment.captured_amount, Decimal("0"))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.WAITING)
        self.assertEqual(self.payment.captured_amount, Decimal("0"))

    def test_process_renew_card_on_file(self):
        """Test processing renew"""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.provider.card_on_file = True
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = json.dumps(
                {
                    "redirectUri": "http://test_redirect_uri.com/",
                    "status": {"statusCode": "SUCCESS"},
                    "orderId": 123,
                }
            )
            post.status_code = 200
            mocked_post.return_value = post
            redirect = self.provider.process_data(
                payment=self.payment, request=mocked_post
            )
            self.assertEqual(redirect.__class__.__name__, "HttpResponseRedirect")
            self.assertEqual(redirect.url, "http://test_redirect_uri.com/")
            mocked_post.assert_called_once_with(
                "http://mock.url/api/v2_1/orders/",
                allow_redirects=False,
                data=JSONEquals(
                    {
                        "products": [
                            {
                                "currency": "USD",
                                "quantity": 10,
                                "name": "foo",
                                "unitPrice": 2000,
                                "subUnit": 100,
                            }
                        ],
                        "extOrderId": "bar_token",
                        "buyer": {
                            "phone": None,
                            "email": "foo@bar.com",
                            "lastName": "Bar",
                            "language": "en",
                            "firstName": "Foo",
                        },
                        "merchantPosId": "123abc",
                        "notifyUrl": "https://example.com/process_url/token",
                        "payMethods": {
                            "payMethod": {"value": "bar_token", "type": "CARD_TOKEN"}
                        },
                        "totalAmount": 22000,
                        "continueUrl": "http://foo_succ.com",
                        "customerIp": "123",
                        "description": "payment",
                        "cardOnFile": "STANDARD_CARDHOLDER",
                        "currencyCode": "USD",
                    },
                ),
                headers={
                    "Authorization": "Bearer test_access_token",
                    "Content-Type": "application/json",
                },
                timeout=REQUEST_TIMEOUT,
            )
        self.assertEqual(self.payment.status, PaymentStatus.WAITING)
        self.assertEqual(self.payment.captured_amount, Decimal("0"))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.WAITING)
        self.assertEqual(self.payment.captured_amount, Decimal("0"))

    def test_autocomplete_with_wallet(self):
        """Test processing renew. The function should return 'success' string, if nothing is required from user."""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = '{"status": {"statusCode": "SUCCESS"}, "orderId": 123}'
            post.status_code = 200
            mocked_post.return_value = post
            self.provider.autocomplete_with_wallet(self.payment)
        self.assertEqual(self.payment.status, PaymentStatus.WAITING)
        self.assertEqual(self.payment.captured_amount, Decimal("0"))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.WAITING)
        self.assertEqual(self.payment.captured_amount, Decimal("0"))

    def test_autocomplete_with_wallet_cvv2(self):
        """Test processing renew when cvv2 form is required - it should return the payment processing URL"""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = json.dumps(
                {
                    "redirectUri": "test_redirect_uri",
                    "status": {"statusCode": "WARNING_CONTINUE_CVV"},
                    "orderId": 123,
                }
            )
            post.status_code = 200
            mocked_post.return_value = post
            try:
                self.provider.autocomplete_with_wallet(self.payment)
            except RedirectNeeded as redirect_url:
                self.assertEqual(str(redirect_url), "https://example.com/payment/token")
        self.assertEqual(self.payment.status, PaymentStatus.WAITING)
        self.assertEqual(self.payment.captured_amount, Decimal("0"))
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.WAITING)
        self.assertEqual(self.payment.captured_amount, Decimal("0"))

    def test_delete_card_token(self):
        """PayU lets only the token owner's trusted_merchant OAuth token delete it."""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        with patch("requests.post") as mocked_post, patch(
            "requests.delete"
        ) as mocked_delete:
            mocked_post.return_value = mock_response(
                200, '{"access_token": "buyer_access_token"}'
            )
            mocked_delete.return_value = mock_response(204, "")
            self.assertTrue(
                self.provider.delete_card_token("FOO_TOKEN", "42", "buyer@example.com")
            )
        mocked_post.assert_called_once_with(
            "http://mock.url/pl/standard/user/oauth/authorize",
            data={
                "grant_type": "trusted_merchant",
                "client_id": POS_ID,
                "client_secret": SECRET,
                "email": "buyer@example.com",
                "ext_customer_id": "42",
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=REQUEST_TIMEOUT,
        )
        mocked_delete.assert_called_once_with(
            "http://mock.url/api/v2_1/tokens/FOO_TOKEN",
            headers={
                "Authorization": "Bearer buyer_access_token",
                "Content-Type": "application/json",
            },
            timeout=REQUEST_TIMEOUT,
        )
        self.assertEqual(self.provider.token, "test_access_token")

    def test_get_paymethod_tokens(self):
        """Test delete_card_token()"""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.transaction_id = "1234"
        with patch("requests.get") as mocked_post:
            post = MagicMock()
            post.text = json.dumps(
                {"cardTokens": [{"name": "Google Pay", "status": "ENABLED"}]}
            )
            post.status_code = 200
            mocked_post.return_value = post
            rdict = self.provider.get_paymethod_tokens()
            self.assertEqual(rdict["cardTokens"][0]["name"], "Google Pay")
            mocked_post.assert_called_with(
                "http://mock.url/api/v2_1/paymethods/",
                headers={
                    "Authorization": "Bearer test_access_token",
                    "Content-Type": "application/json",
                },
                timeout=REQUEST_TIMEOUT,
            )

    def test_reject_order(self):
        """Test processing renew"""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.transaction_id = "1234"
        with patch("requests.delete") as mocked_post:
            post = MagicMock()
            post.text = '{"status": {"statusCode": "SUCCESS"}}'
            post.status_code = 200
            mocked_post.return_value = post
            rejected = self.provider.reject_order(self.payment)
            self.assertTrue(rejected)
            mocked_post.assert_called_with(
                "http://mock.url/api/v2_1/orders/1234",
                headers={
                    "Authorization": "Bearer test_access_token",
                    "Content-Type": "application/json",
                },
                timeout=REQUEST_TIMEOUT,
            )
        self.assertEqual(self.payment.status, PaymentStatus.REJECTED)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.REJECTED)

    def test_reject_order_error(self):
        """Test processing renew"""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.transaction_id = "1234"
        with patch("requests.delete") as mocked_post:
            post = MagicMock()
            post.text = '{"status": {"statusCode": "FAIL"}}'
            post.status_code = 200
            mocked_post.return_value = post
            rejected = self.provider.reject_order(self.payment)
            self.assertFalse(rejected)
            mocked_post.assert_called_with(
                "http://mock.url/api/v2_1/orders/1234",
                headers={
                    "Authorization": "Bearer test_access_token",
                    "Content-Type": "application/json",
                },
                timeout=REQUEST_TIMEOUT,
            )
        self.assertEqual(self.payment.status, PaymentStatus.WAITING)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.WAITING)

    def test_refund(self):
        with warnings.catch_warnings(record=True) as caught_warnings:
            warnings.simplefilter("always")
            self.set_up_provider(
                True,
                True,
                get_refund_description=lambda payment, amount: f"desc {payment.transaction_id} {amount}",
                get_refund_ext_id=lambda payment, amount: f"ext {payment.transaction_id} {amount}",
            )
        payment_extra_data_refund_response_previous = {
            "orderId": "1234",
            "refund": {
                "refundId": "5000009986",
                "extRefundId": "ext 1234 10",
                "amount": "1000",
                "currencyCode": "USD",
                "description": "desc 1234 10",
                "creationDateTime": "2020-07-02T08:19:03.896+02:00",
                "status": "PENDING",
                "statusDateTime": "2020-07-02T08:19:04.013+02:00",
            },
            "status": {
                "statusCode": "SUCCESS",
                "statusDesc": "Refund queued for processing",
            },
        }
        self.payment.transaction_id = "1234"
        self.payment.captured_amount = Decimal(210)
        self.payment.extra_data = json.dumps(
            {"refund_responses": [payment_extra_data_refund_response_previous]}
        )
        self.payment.change_status(PaymentStatus.CONFIRMED)
        self.payment.save()
        refund_request_response_body = {
            "orderId": "1234",
            "refund": {
                "refundId": "5000009987",
                "extRefundId": "ext 1234 110",
                "amount": "11000",
                "currencyCode": "USD",
                "description": "desc 1234 110",
                "creationDateTime": "2020-07-02T09:19:03.896+02:00",
                "status": "PENDING",
                "statusDateTime": "2020-07-02T09:19:04.013+02:00",
            },
            "status": {
                "statusCode": "SUCCESS",
                "statusDesc": "Refund queued for processing",
            },
        }
        refund_request_patch = self._patch_refund(
            base_payu_url="http://mock.url",
            order_id="1234",
            access_token="test_access_token",
            amount=11000,
            currency_code="USD",
            description="desc 1234 110",
            ext_refund_id="ext 1234 110",
            response_body=refund_request_response_body,
        )

        with refund_request_patch as refund_request_mock:
            amount = self.provider.refund(self.payment, Decimal(110))

        self.assertEqual(refund_request_mock.call_count, 1)
        self.assertEqual(amount, Decimal(0))
        self.assertEqual(self.payment.total, Decimal(220))
        self.assertEqual(self.payment.captured_amount, Decimal(210))
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertEqual(
            json.loads(self.payment.extra_data)["refund_responses"],
            [payment_extra_data_refund_response_previous, refund_request_response_body],
        )
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.total, Decimal(220))
        self.assertEqual(self.payment.captured_amount, Decimal(210))
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertEqual(
            json.loads(self.payment.extra_data)["refund_responses"],
            [payment_extra_data_refund_response_previous, refund_request_response_body],
        )
        self.assert_no_package_warnings(caught_warnings)

    def test_refund_no_amount(self):
        with warnings.catch_warnings(record=True) as caught_warnings:
            warnings.simplefilter("always")
            self.set_up_provider(
                True,
                True,
                get_refund_description=lambda payment, amount: f"desc {payment.transaction_id} {amount}",
                get_refund_ext_id=lambda payment, amount: f"ext {payment.transaction_id} {amount}",
            )
        self.payment.transaction_id = "1234"
        self.payment.captured_amount = self.payment.total
        self.payment.change_status(PaymentStatus.CONFIRMED)
        self.payment.save()
        refund_request_response_body = {
            "orderId": "1234",
            "refund": {
                "refundId": "5000009987",
                "extRefundId": "ext 1234 None",
                "amount": "22000",
                "currencyCode": "USD",
                "description": "desc 1234 None",
                "creationDateTime": "2020-07-02T09:19:03.896+02:00",
                "status": "PENDING",
                "statusDateTime": "2020-07-02T09:19:04.013+02:00",
            },
            "status": {
                "statusCode": "SUCCESS",
                "statusDesc": "Refund queued for processing",
            },
        }
        refund_request_patch = self._patch_refund(
            base_payu_url="http://mock.url",
            order_id="1234",
            access_token="test_access_token",
            amount=None,
            currency_code="USD",
            description="desc 1234 None",
            ext_refund_id="ext 1234 None",
            response_body=refund_request_response_body,
        )

        with refund_request_patch as refund_request_mock:
            amount = self.provider.refund(self.payment)

        self.assertEqual(refund_request_mock.call_count, 1)
        self.assertEqual(amount, Decimal(0))
        self.assertEqual(self.payment.total, Decimal(220))
        self.assertEqual(self.payment.captured_amount, Decimal(220))
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertEqual(
            json.loads(self.payment.extra_data)["refund_responses"],
            [refund_request_response_body],
        )
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.total, Decimal(220))
        self.assertEqual(self.payment.captured_amount, Decimal(220))
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertEqual(
            json.loads(self.payment.extra_data)["refund_responses"],
            [refund_request_response_body],
        )
        self.assert_no_package_warnings(caught_warnings)

    def test_refund_no_get_refund_ext_id(self):
        with warnings.catch_warnings(record=True) as caught_warnings:
            warnings.simplefilter("always")
            self.set_up_provider(
                True,
                True,
                get_refund_description=lambda payment, amount: f"desc {payment.transaction_id} {amount}",
            )
        self.payment.transaction_id = "1234"
        self.payment.captured_amount = self.payment.total
        self.payment.change_status(PaymentStatus.CONFIRMED)
        self.payment.save()
        refund_request_response_body = {
            "orderId": "1234",
            "refund": {
                "refundId": "5000009987",
                "extRefundId": "caf231c5-cbc1-4af3-96b7-95798b1cb846",
                "amount": "11000",
                "currencyCode": "USD",
                "description": "desc 1234 110",
                "creationDateTime": "2020-07-02T09:19:03.896+02:00",
                "status": "PENDING",
                "statusDateTime": "2020-07-02T09:19:04.013+02:00",
            },
            "status": {
                "statusCode": "SUCCESS",
                "statusDesc": "Refund queued for processing",
            },
        }
        refund_request_patch = self._patch_refund(
            base_payu_url="http://mock.url",
            order_id="1234",
            access_token="test_access_token",
            amount=11000,
            currency_code="USD",
            description="desc 1234 110",
            ext_refund_id="caf231c5-cbc1-4af3-96b7-95798b1cb846",
            response_body=refund_request_response_body,
        )

        with refund_request_patch as refund_request_mock:
            with patch(
                "uuid.uuid4", return_value="caf231c5-cbc1-4af3-96b7-95798b1cb846"
            ):
                amount = self.provider.refund(self.payment, Decimal(110))

        self.assertEqual(refund_request_mock.call_count, 1)
        self.assertEqual(amount, Decimal(0))
        self.assertEqual(self.payment.total, Decimal(220))
        self.assertEqual(self.payment.captured_amount, Decimal(220))
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertEqual(
            json.loads(self.payment.extra_data)["refund_responses"],
            [refund_request_response_body],
        )
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.total, Decimal(220))
        self.assertEqual(self.payment.captured_amount, Decimal(220))
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertEqual(
            json.loads(self.payment.extra_data)["refund_responses"],
            [refund_request_response_body],
        )
        self.assert_no_package_warnings(caught_warnings)

    def test_refund_no_ext_id(self):
        with warnings.catch_warnings(record=True) as caught_warnings:
            warnings.simplefilter("always")
            self.set_up_provider(
                True,
                True,
                get_refund_description=lambda payment, amount: f"desc {payment.transaction_id} {amount}",
                get_refund_ext_id=lambda payment, amount: None,
            )
        self.payment.transaction_id = "1234"
        self.payment.captured_amount = self.payment.total
        self.payment.change_status(PaymentStatus.CONFIRMED)
        self.payment.save()
        refund_request_response_body = {
            "orderId": "1234",
            "refund": {
                "refundId": "5000009987",
                "amount": "11000",
                "currencyCode": "USD",
                "description": "desc 1234 110",
                "creationDateTime": "2020-07-02T09:19:03.896+02:00",
                "status": "PENDING",
                "statusDateTime": "2020-07-02T09:19:04.013+02:00",
            },
            "status": {
                "statusCode": "SUCCESS",
                "statusDesc": "Refund queued for processing",
            },
        }
        refund_request_patch = self._patch_refund(
            base_payu_url="http://mock.url",
            order_id="1234",
            access_token="test_access_token",
            amount=11000,
            currency_code="USD",
            description="desc 1234 110",
            ext_refund_id=None,
            response_body=refund_request_response_body,
        )

        with refund_request_patch as refund_request_mock:
            amount = self.provider.refund(self.payment, Decimal(110))

        self.assertEqual(refund_request_mock.call_count, 1)
        self.assertEqual(amount, Decimal(0))
        self.assertEqual(self.payment.total, Decimal(220))
        self.assertEqual(self.payment.captured_amount, Decimal(220))
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertEqual(
            json.loads(self.payment.extra_data)["refund_responses"],
            [refund_request_response_body],
        )
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.total, Decimal(220))
        self.assertEqual(self.payment.captured_amount, Decimal(220))
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertEqual(
            json.loads(self.payment.extra_data)["refund_responses"],
            [refund_request_response_body],
        )
        self.assert_no_package_warnings(caught_warnings)

    def test_refund_no_ext_id_twice(self):
        with warnings.catch_warnings(record=True) as caught_warnings:
            warnings.simplefilter("always")
            self.set_up_provider(
                True,
                True,
                get_refund_description=lambda payment, amount: f"desc {payment.transaction_id} {amount}",
                get_refund_ext_id=lambda payment, amount: None,
            )
        self.payment.transaction_id = "1234"
        self.payment.captured_amount = self.payment.total
        self.payment.change_status(PaymentStatus.CONFIRMED)
        self.payment.save()
        refund_request_response_body = {
            "orderId": "1234",
            "refund": {
                "refundId": "5000009987",
                "amount": "20000",
                "currencyCode": "USD",
                "description": "desc 1234 200",
                "creationDateTime": "2020-07-02T09:19:03.896+02:00",
                "status": "PENDING",
                "statusDateTime": "2020-07-02T09:19:04.013+02:00",
            },
            "status": {
                "statusCode": "SUCCESS",
                "statusDesc": "Refund queued for processing",
            },
        }
        refund_request_patch = self._patch_refund(
            base_payu_url="http://mock.url",
            order_id="1234",
            access_token="test_access_token",
            amount=20000,
            currency_code="USD",
            description="desc 1234 200",
            ext_refund_id=None,
            response_body=refund_request_response_body,
        )

        with refund_request_patch as refund_request_mock:
            amount1 = self.provider.refund(self.payment, Decimal(200))
            amount2 = self.provider.refund(self.payment, Decimal(200))

        self.assertEqual(refund_request_mock.call_count, 2)
        self.assertEqual(amount2, amount1)
        self.assertEqual(amount2, Decimal(0))
        self.assertEqual(self.payment.total, Decimal(220))
        self.assertEqual(self.payment.captured_amount, Decimal(220))
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertEqual(
            json.loads(self.payment.extra_data)["refund_responses"],
            [refund_request_response_body, refund_request_response_body],
        )
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.total, Decimal(220))
        self.assertEqual(self.payment.captured_amount, Decimal(220))
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertEqual(
            json.loads(self.payment.extra_data)["refund_responses"],
            [refund_request_response_body, refund_request_response_body],
        )
        self.assert_no_package_warnings(caught_warnings)

    def test_refund_pending(self):
        with warnings.catch_warnings(record=True) as caught_warnings:
            warnings.simplefilter("always")
            self.set_up_provider(
                True,
                True,
                get_refund_description=lambda payment, amount: f"desc {payment.transaction_id} {amount}",
                get_refund_ext_id=lambda payment, amount: f"ext {payment.transaction_id} {amount}",
            )
        self.payment.transaction_id = "1234"
        self.payment.captured_amount = self.payment.total
        self.payment.change_status(PaymentStatus.CONFIRMED)
        self.payment.save()
        refund_request_response_body = {
            "orderId": "1234",
            "refund": {
                "refundId": "5000009987",
                "extRefundId": "ext 1234 110",
                "amount": "11000",
                "currencyCode": "USD",
                "description": "desc 1234 110",
                "creationDateTime": "2020-07-02T09:19:03.896+02:00",
                "status": "PENDING",
                "statusDateTime": "2020-07-02T09:19:04.013+02:00",
            },
            "status": {
                "statusCode": "SUCCESS",
                "statusDesc": "Refund queued for processing",
            },
        }
        refund_request_patch = self._patch_refund(
            base_payu_url="http://mock.url",
            order_id="1234",
            access_token="test_access_token",
            amount=11000,
            currency_code="USD",
            description="desc 1234 110",
            ext_refund_id="ext 1234 110",
            response_body=refund_request_response_body,
        )

        with refund_request_patch as refund_request_mock:
            amount = self.provider.refund(self.payment, Decimal(110))

        self.assertEqual(refund_request_mock.call_count, 1)
        self.assertEqual(amount, Decimal(0))
        self.assertEqual(self.payment.total, Decimal(220))
        self.assertEqual(self.payment.captured_amount, Decimal(220))
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertEqual(
            json.loads(self.payment.extra_data)["refund_responses"],
            [refund_request_response_body],
        )
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.total, Decimal(220))
        self.assertEqual(self.payment.captured_amount, Decimal(220))
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertEqual(
            json.loads(self.payment.extra_data)["refund_responses"],
            [refund_request_response_body],
        )
        self.assert_no_package_warnings(caught_warnings)

    def test_refund_canceled(self):
        with warnings.catch_warnings(record=True) as caught_warnings:
            warnings.simplefilter("always")
            self.set_up_provider(
                True,
                True,
                get_refund_description=lambda payment, amount: f"desc {payment.transaction_id} {amount}",
                get_refund_ext_id=lambda payment, amount: f"ext {payment.transaction_id} {amount}",
            )
        self.payment.transaction_id = "1234"
        self.payment.captured_amount = self.payment.total
        self.payment.change_status(PaymentStatus.CONFIRMED)
        self.payment.save()
        refund_request_response_body = {
            "orderId": "1234",
            "refund": {
                "refundId": "5000009987",
                "extRefundId": "ext 1234 110",
                "amount": "11000",
                "currencyCode": "USD",
                "description": "desc 1234 110",
                "creationDateTime": "2020-07-02T09:19:03.896+02:00",
                "status": "CANCELED",
                "statusDateTime": "2020-07-02T09:19:04.013+02:00",
            },
            "status": {
                "statusCode": "SUCCESS",
                "statusDesc": "Refund queued for processing",
            },
        }
        refund_request_patch = self._patch_refund(
            base_payu_url="http://mock.url",
            order_id="1234",
            access_token="test_access_token",
            amount=11000,
            currency_code="USD",
            description="desc 1234 110",
            ext_refund_id="ext 1234 110",
            response_body=refund_request_response_body,
        )

        with self.assertRaisesRegex(
            ValueError, "refund 5000009987 of payment 1 canceled"
        ):
            with refund_request_patch as refund_request_mock:
                self.provider.refund(self.payment, Decimal(110))

        self.assertEqual(refund_request_mock.call_count, 1)
        self.assertEqual(self.payment.total, Decimal(220))
        self.assertEqual(self.payment.captured_amount, Decimal(220))
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertEqual(
            json.loads(self.payment.extra_data)["refund_responses"],
            [refund_request_response_body],
        )
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.total, Decimal(220))
        self.assertEqual(self.payment.captured_amount, Decimal(220))
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertEqual(
            json.loads(self.payment.extra_data)["refund_responses"],
            [refund_request_response_body],
        )
        self.assert_no_package_warnings(caught_warnings)

    def test_refund_error(self):
        with warnings.catch_warnings(record=True) as caught_warnings:
            warnings.simplefilter("always")
            self.set_up_provider(
                True,
                True,
                get_refund_description=lambda payment, amount: f"desc {payment.transaction_id} {amount}",
                get_refund_ext_id=lambda payment, amount: f"ext {payment.transaction_id} {amount}",
            )
        self.payment.transaction_id = "1234"
        self.payment.captured_amount = self.payment.total
        self.payment.change_status(PaymentStatus.CONFIRMED)
        self.payment.save()
        refund_request_response_body = {
            "status": {
                "statusCode": "OPENPAYU_BUSINESS_ERROR",
                "severity": "ERROR",
                "code": "9102",
                "codeLiteral": "NO_BALANCE",
                "statusDesc": "Lack of funds in account",
            }
        }
        refund_request_patch = self._patch_refund(
            base_payu_url="http://mock.url",
            order_id="1234",
            access_token="test_access_token",
            amount=11000,
            currency_code="USD",
            description="desc 1234 110",
            ext_refund_id="ext 1234 110",
            response_body=refund_request_response_body,
        )

        with self.assertRaisesRegex(
            PayuRefundRejectedError,
            r"refund \?\?\? of payment 1 failed: code=9102, "
            r"statusCode=OPENPAYU_BUSINESS_ERROR, "
            r"codeLiteral=NO_BALANCE, "
            r"statusDesc=Lack of funds in account",
        ) as raised:
            with refund_request_patch as refund_request_mock:
                self.provider.refund(self.payment, Decimal(110))

        self.assertIsInstance(raised.exception, ValueError)
        self.assertEqual(
            (
                raised.exception.code,
                raised.exception.status_code,
                raised.exception.code_literal,
                raised.exception.status_desc,
            ),
            (
                "9102",
                "OPENPAYU_BUSINESS_ERROR",
                "NO_BALANCE",
                "Lack of funds in account",
            ),
        )

        self.assertEqual(refund_request_mock.call_count, 1)
        self.assertEqual(self.payment.total, Decimal(220))
        self.assertEqual(self.payment.captured_amount, Decimal(220))
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertEqual(
            json.loads(self.payment.extra_data)["refund_responses"],
            [refund_request_response_body],
        )
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.total, Decimal(220))
        self.assertEqual(self.payment.captured_amount, Decimal(220))
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertEqual(
            json.loads(self.payment.extra_data)["refund_responses"],
            [refund_request_response_body],
        )
        self.assert_no_package_warnings(caught_warnings)

    def test_refund_no_get_refund_description(self):
        with warnings.catch_warnings(record=True) as caught_warnings:
            warnings.simplefilter("always")
            self.set_up_provider(
                True,
                True,
                get_refund_ext_id=lambda payment, amount: f"ext {payment.transaction_id} {amount}",
            )
        self.payment.transaction_id = "1234"
        self.payment.captured_amount = self.payment.total
        self.payment.change_status(PaymentStatus.CONFIRMED)
        self.payment.save()

        with self.assertRaisesRegex(ValueError, r"^get_refund_description not set"):
            self.provider.refund(self.payment, Decimal(110))

        self.assertEqual(self.payment.total, Decimal(220))
        self.assertEqual(self.payment.captured_amount, Decimal(220))
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertFalse(
            json.loads(self.payment.extra_data).get("refund_responses", [])
        )
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.total, Decimal(220))
        self.assertEqual(self.payment.captured_amount, Decimal(220))
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertFalse(
            json.loads(self.payment.extra_data).get("refund_responses", [])
        )
        relevant_warnings = [
            w for w in caught_warnings if "site-packages" not in w.filename
        ]
        self.assertEqual(len(relevant_warnings), 1)
        self.assertTrue(issubclass(relevant_warnings[0].category, DeprecationWarning))
        self.assertEqual(
            str(relevant_warnings[0].message),
            "A default value of get_refund_description is deprecated. Set it to a callable instead.",
        )

    def _set_up_confirmed_payment_for_refund(self):
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.transaction_id = "1234"
        self.payment.captured_amount = Decimal(210)
        self.payment.change_status(PaymentStatus.CONFIRMED)
        self.payment.save()

    def _refund_with_response(self, response_body):
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = json.dumps(response_body)
            post.status_code = 200
            mocked_post.return_value = post
            return self.provider.refund(self.payment)

    def test_refund_response_without_status(self):
        """A refund response without a status dict raises PayuApiError."""
        self._set_up_confirmed_payment_for_refund()
        with self.assertRaisesRegex(PayuApiError, "invalid response to refund"):
            self._refund_with_response({})

    def test_refund_response_without_refund_id(self):
        """A SUCCESS refund response without refundId raises PayuApiError."""
        self._set_up_confirmed_payment_for_refund()
        with self.assertRaisesRegex(PayuApiError, "invalid response to refund"):
            self._refund_with_response({"status": {"statusCode": "SUCCESS"}})

    def test_refund_response_with_incomplete_refund(self):
        """A refund response missing amount/currency raises PayuApiError."""
        self._set_up_confirmed_payment_for_refund()
        with self.assertRaisesRegex(PayuApiError, "invalid response to refund 5000"):
            self._refund_with_response(
                {"status": {"statusCode": "SUCCESS"}, "refund": {"refundId": "5000"}}
            )

    def test_refund_response_with_unexpected_refund_status(self):
        """A refund reported in an unknown status raises PayuApiError."""
        self._set_up_confirmed_payment_for_refund()
        with self.assertRaisesRegex(PayuApiError, "invalid status of refund 5000"):
            self._refund_with_response(
                {
                    "orderId": "1234",
                    "status": {"statusCode": "SUCCESS"},
                    "refund": {
                        "refundId": "5000",
                        "status": "WAITING",
                        "currencyCode": "USD",
                        "amount": "1000",
                    },
                }
            )

    def test_post_request_gives_up_after_token_retries(self):
        """post_request stops retrying when PayU keeps rejecting the token."""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = '{"error": "invalid_token"}'
            post.status_code = 401
            mocked_post.return_value = post
            with patch.object(self.provider, "get_access_token", return_value="tok"):
                with self.assertRaisesRegex(
                    PayuApiError, "Unable to regain authorization token"
                ):
                    self.provider.post_request("http://payu.example/api")

    def test_get_access_token_non_json_response(self):
        """A non-JSON body from the auth endpoint raises PayuApiError."""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = "<html>502 Bad Gateway</html>"
            post.status_code = 502
            mocked_post.return_value = post
            with self.assertRaises(PayuApiError):
                self.provider.get_access_token(POS_ID, SECRET)

    def test_get_form_redirects_to_pending_3ds(self):
        """A payment with a stored 3ds_url redirects there instead of a form."""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.extra_data = json.dumps({"3ds_url": "http://3ds.example"})
        self.payment.save()
        with self.assertRaises(RedirectNeeded) as cm:
            self.provider.get_form(self.payment, data={"some": "post-data"})
        self.assertEqual(str(cm.exception.args[0]), "http://3ds.example")

    def test_get_form_error_form_when_not_waiting(self):
        """A payment past WAITING gets the error form, not the widget."""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.extra_data = ""
        self.payment.status = PaymentStatus.CONFIRMED
        form = self.provider.get_form(self.payment)
        self.assertIsInstance(form, PaymentErrorForm)

    def test_extra_data_helpers_with_empty_extra_data(self):
        """add_extra_data/add_new_status start from an empty extra_data."""
        self.payment.extra_data = ""
        self.payment.save()
        add_new_status(self.payment, {"statusCode": "TEST"})
        add_new_status(self.payment, {"statusCode": "TEST2"})
        self.assertEqual(
            json.loads(self.payment.extra_data)["statuses"],
            [{"statusCode": "TEST"}, {"statusCode": "TEST2"}],
        )
        self.payment.extra_data = ""
        self.payment.save()
        add_extra_data(self.payment, {"foo": "bar"})
        self.assertEqual(json.loads(self.payment.extra_data), {"foo": "bar"})

    def test_process_data_unrecognized_request(self):
        """A POST without any known field is answered with a 500."""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.token = None
        mocked_request = MagicMock()
        mocked_request.POST = {"unrelated": "field"}
        mocked_request.META = {}
        response = self.provider.process_data(
            payment=self.payment, request=mocked_request
        )
        self.assertEqual(response.status_code, 500)
        self.assertIn(b"request not recognized", response.content)

    def test_process_notification_refund_exceeding_captured_is_logged(self):
        """A FINALIZED refund larger than captured_amount logs an error."""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.captured_amount = Decimal(210)
        self.payment.change_status(PaymentStatus.CONFIRMED)
        self.payment.save()
        mocked_request = MagicMock()
        mocked_request.body = json.dumps(
            {
                "order": {"status": "COMPLETED"},
                "refund": {
                    "amount": "999900",
                    "currencyCode": "USD",
                    "status": "FINALIZED",
                    "reasonDescription": "over-refund",
                },
            }
        ).encode("utf8")
        signature = hashlib.md5(
            mocked_request.body + SECOND_KEY.encode("utf8")
        ).hexdigest()
        mocked_request.META = {
            "CONTENT_TYPE": "application/json",
            "HTTP_OPENPAYU_SIGNATURE": "signature={};algorithm=MD5".format(signature),
        }
        mocked_request.status_code = 200
        with self.assertLogs("payments_payu.provider", level="ERROR") as logs:
            ret_val = self.provider.process_data(
                payment=self.payment, request=mocked_request
            )
        self.assertEqual(ret_val.content, b"ok")
        self.assertIn("greater than the payment's captured_amount", logs.output[0])

    def test_payment_processor_serializes_validity_time(self):
        """An explicitly set validityTime ends up in the order json."""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        processor = self.provider.get_processor(self.payment)
        processor.pos_id = POS_ID
        processor.validityTime = 3600
        self.assertEqual(processor.as_json()["validityTime"], 3600)

    def test_process_widget_without_recurring_or_express(self):
        """A plain one-off widget order sends neither recurring nor payMethods."""
        self.set_up_provider(
            False, False, get_refund_description=lambda payment, amount: "test"
        )
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = '{"status": {"statusCode": "SUCCESS"}, "orderId": 123}'
            post.status_code = 200
            mocked_post.return_value = post
            self.provider.process_widget(self.payment, "TOKEN")
            sent_data = json.loads(mocked_post.call_args[1]["data"])
        self.assertNotIn("recurring", sent_data)
        self.assertNotIn("payMethods", sent_data)

    def test_get_form_widget_without_recurring(self):
        """A non-recurring provider renders the widget without recurring-payment."""
        self.set_up_provider(
            False, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.token = None
        self.payment.extra_data = ""
        form = self.provider.get_form(payment=self.payment)
        self.assertEqual(form.__class__.__name__, "WidgetPaymentForm")
        rendered = form.fields["script"].widget.render("a", "b")
        self.assertNotIn("recurring-payment", rendered)

    def test_payment_processor_minimal_json(self):
        """as_json works without buyer/continueUrl/validityTime/paymethods."""
        processor = PaymentProcessor(
            order=iter([]),
            notify_url="http://notify.example",
            currency="USD",
            description="test",
            customer_ip="127.0.0.1",
            total=Decimal(10),
            tax=Decimal(0),
        )
        processor.pos_id = POS_ID
        processor.external_id = "ext-1"
        json_dict = processor.as_json()
        self.assertNotIn("buyer", json_dict)
        self.assertNotIn("continueUrl", json_dict)
        self.assertNotIn("validityTime", json_dict)
        self.assertNotIn("payMethods", json_dict)

    def test_process_notification_unsupported_algorithm(self):
        """A notification signed with a non-MD5 algorithm is answered 500."""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        mocked_request = MagicMock()
        mocked_request.body = json.dumps({"order": {"status": "COMPLETED"}}).encode(
            "utf8"
        )
        mocked_request.META = {
            "CONTENT_TYPE": "application/json",
            "HTTP_OPENPAYU_SIGNATURE": "signature=abc;algorithm=SHA256",
        }
        response = self.provider.process_data(
            payment=self.payment, request=mocked_request
        )
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.content, b"not ok")

    def test_payment_processor_setters_ignore_second_call(self):
        """set_paymethod/set_buyer_data keep the first value on repeat calls."""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        processor = self.provider.get_processor(self.payment)
        processor.set_paymethod(value="jp", method_type="PBL")
        processor.set_paymethod(value="other", method_type="CARD_TOKEN")
        self.assertEqual(
            processor.paymethods["payMethod"], {"type": "PBL", "value": "jp"}
        )
        first_buyer = dict(processor.buyer)
        processor.set_buyer_data("Other", "Person", "other@example.com", None, "en")
        self.assertEqual(processor.buyer, first_buyer)

    def _post_widget_token(self, response_body):
        self.payment.token = None
        mocked_request = MagicMock()
        mocked_request.POST = {"value": "CARD_TOKEN"}
        mocked_request.META = {}
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = json.dumps(response_body)
            post.status_code = 400
            mocked_post.return_value = post
            return self.provider.process_data(
                payment=self.payment, request=mocked_request
            )

    INVALID_TOKEN_RESPONSE = {
        "status": {
            "statusCode": "ERROR_VALUE_INVALID",
            "code": "8342",
            "codeLiteral": "INVALID_TOKEN",
            "statusDesc": "Invalid or expired token",
        }
    }

    def test_widget_invalid_token_keeps_saved_card(self):
        """INVALID_TOKEN on a one-time widget token says nothing about the
        saved card.

        The buyer types a new card although a saved one exists (host returns
        no renew token: replacing the card, or a one-off variant). PayU refuses
        the widget token - typically the same single-use token POSTed twice.
        The saved card must stay usable for renewals.
        """
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.token = "SAVED_CARD_TOKEN"
        mocked_request = MagicMock()
        mocked_request.POST = {"value": "ONE_TIME_WIDGET_TOKEN"}
        mocked_request.META = {}
        with patch.object(Payment, "get_renew_token", return_value=None):
            with patch("requests.post") as mocked_post:
                post = MagicMock()
                post.text = json.dumps(self.INVALID_TOKEN_RESPONSE)
                post.status_code = 400
                mocked_post.return_value = post
                self.provider.process_data(payment=self.payment, request=mocked_request)
        self.assertEqual(self.payment.status, PaymentStatus.ERROR)
        self.assertIs(self.payment.renew_token_invalidated, False)
        self.assertEqual(self.payment.token, "SAVED_CARD_TOKEN")

    def test_widget_invalid_token_with_other_saved_card_keeps_it(self):
        """A saved card exists but the buyer pays with a new widget token (no
        recurring payments): PayU refusing the new token keeps the saved one."""
        self.set_up_provider(
            False, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.token = "SAVED_CARD_TOKEN"
        mocked_request = MagicMock()
        mocked_request.POST = {"value": "ONE_TIME_WIDGET_TOKEN"}
        mocked_request.META = {}
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = json.dumps(self.INVALID_TOKEN_RESPONSE)
            post.status_code = 400
            mocked_post.return_value = post
            self.provider.process_data(payment=self.payment, request=mocked_request)
        self.assertEqual(self.payment.status, PaymentStatus.ERROR)
        self.assertIs(self.payment.renew_token_invalidated, False)
        self.assertEqual(self.payment.token, "SAVED_CARD_TOKEN")

    def test_hosted_checkout_does_not_need_renew_token_getter(self):
        """A hosted (pay-by-link) checkout sends no card token, so a payment
        model without get_renew_token() still gets its PayU redirect."""
        self.set_up_provider(
            False, False, get_refund_description=lambda payment, amount: "test"
        )
        with patch.object(Payment, "get_renew_token", None):
            with patch("requests.post") as mocked_post:
                post = MagicMock()
                post.text = json.dumps(
                    {
                        "redirectUri": "test_redirect_uri",
                        "status": {"statusCode": "SUCCESS"},
                        "orderId": 123,
                    }
                )
                post.status_code = 200
                mocked_post.return_value = post
                with self.assertRaises(RedirectNeeded) as context:
                    self.provider.get_form(payment=self.payment)
        self.assertEqual(context.exception.args[0], "test_redirect_uri")

    def test_renew_invalid_token_invalidates_renew_token(self):
        """A permanent INVALID_TOKEN error on the stored token drops it.

        Retrying a token PayU no longer knows can never succeed - the renewal
        task must stop selecting the account and interactive users must get a
        fresh card widget instead of a guaranteed failure.
        """
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self._renew_with_response(self.INVALID_TOKEN_RESPONSE)
        self.assertEqual(self.payment.status, PaymentStatus.ERROR)
        self.assertIs(self.payment.renew_token_invalidated, True)

    def _renew_with_response(self, response_body):
        with patch("requests.post") as mocked_post:
            post = MagicMock()
            post.text = json.dumps(response_body)
            post.status_code = 400
            mocked_post.return_value = post
            self.provider.process_data(payment=self.payment, request=mocked_post)

    def test_renew_with_unverified_first_payment_invalidates_renew_token(self):
        """PayU refuses every merchant-initiated charge on a token whose first
        payment was never verified (code 108) - retrying can never succeed, so
        the token is as dead as an INVALID_TOKEN one."""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self._renew_with_response(
            {
                "status": {
                    "statusCode": "ERROR_VALUE_INVALID",
                    "code": "108",
                    "codeLiteral": "ERROR_VALUE_INVALID",
                    "statusDesc": "Wrong params. You're trying to send MIT/Recurring "
                    "request for non-verified first payment (recurring=true, "
                    "cardOnFile=null, firstPaymentVerified=false)",
                }
            }
        )
        self.assertEqual(self.payment.status, PaymentStatus.ERROR)
        self.assertIs(self.payment.renew_token_invalidated, True)

    def test_renew_with_other_wrong_params_keeps_renew_token(self):
        """Code 108 is PayU's generic "wrong params": a bad request of ours must
        not drop every member's card."""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self._renew_with_response(
            {
                "status": {
                    "statusCode": "ERROR_VALUE_INVALID",
                    "code": "108",
                    "codeLiteral": "ERROR_VALUE_INVALID",
                    "statusDesc": "Wrong params. currencyCode is invalid",
                }
            }
        )
        self.assertEqual(self.payment.status, PaymentStatus.ERROR)
        self.assertIs(self.payment.renew_token_invalidated, False)

    def test_create_order_business_error_keeps_renew_token(self):
        """A non-token error (e.g. antifraud) must not drop the renew token."""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self._post_widget_token(
            {"status": {"statusCode": "BUSINESS_ERROR", "codeLiteral": "Foo code"}}
        )
        self.assertIs(self.payment.renew_token_invalidated, False)

    def test_create_order_invalid_token_without_host_hook(self):
        """A host Payment without invalidate_renew_token only gets a warning."""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        with patch.object(Payment, "invalidate_renew_token", None):
            with self.assertLogs("payments_payu.provider", level="WARNING") as logs:
                self._renew_with_response(
                    {
                        "status": {
                            "statusCode": "ERROR_VALUE_INVALID",
                            "codeLiteral": "INVALID_TOKEN",
                        }
                    }
                )
        self.assertTrue(
            any(
                "does not implement invalidate_renew_token" in line
                for line in logs.output
            ),
            logs.output,
        )
        self.assertEqual(self.payment.status, PaymentStatus.ERROR)

    def _notify_canceled(self):
        mocked_request = MagicMock()
        mocked_request.body = json.dumps(
            {
                "order": dict(
                    self.provider.get_processor(self.payment).as_json(),
                    orderId=self.payment.transaction_id,
                    orderCreateDate="2012-12-31T12:00:00",
                    status="CANCELED",
                )
            }
        ).encode("utf8")
        signature = hashlib.md5(
            mocked_request.body + SECOND_KEY.encode("utf8")
        ).hexdigest()
        mocked_request.META = {
            "CONTENT_TYPE": "application/json",
            "HTTP_OPENPAYU_SIGNATURE": "signature={};algorithm=MD5".format(signature),
        }
        mocked_request.status_code = 200
        return self.provider.process_data(payment=self.payment, request=mocked_request)

    def _notify(self, body):
        mocked_request = MagicMock()
        mocked_request.body = json.dumps(body).encode("utf8")
        signature = hashlib.md5(
            mocked_request.body + SECOND_KEY.encode("utf8")
        ).hexdigest()
        mocked_request.META = {
            "CONTENT_TYPE": "application/json",
            "HTTP_OPENPAYU_SIGNATURE": "signature={};algorithm=MD5".format(signature),
        }
        return self.provider.process_data(payment=self.payment, request=mocked_request)

    def _completed_order(self, order_id, ext_order_id):
        return {
            "order": {
                "orderId": order_id,
                "extOrderId": ext_order_id,
                "status": "COMPLETED",
                "totalAmount": "22000",
                "currencyCode": "USD",
            }
        }

    def test_process_notification_of_another_order_is_refused(self):
        """A signed notification only applies to the payment's own PayU order."""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.transaction_id = "1234"
        self.payment.save()
        ret_val = self._notify(self._completed_order("9999", "other_token"))
        self.assertEqual(ret_val.status_code, 500)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.WAITING)
        self.assertEqual(self.payment.captured_amount, Decimal("0"))

    def test_process_notification_refund_of_another_order_is_refused(self):
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.transaction_id = "1234"
        self.payment.captured_amount = self.payment.total
        self.payment.change_status(PaymentStatus.CONFIRMED)
        self.payment.save()
        ret_val = self._notify(
            {
                "orderId": "9999",
                "extOrderId": "other_token",
                "refund": {
                    "amount": "22000",
                    "currencyCode": "USD",
                    "status": "FINALIZED",
                    "reasonDescription": "refund",
                },
            }
        )
        self.assertEqual(ret_val.status_code, 500)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertEqual(self.payment.captured_amount, Decimal(220))

    def test_process_notification_of_own_order_is_applied(self):
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.transaction_id = "1234"
        self.payment.save()
        ret_val = self._notify(self._completed_order("1234", "bar_token"))
        self.assertEqual(ret_val.content, b"ok")
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)
        self.assertEqual(self.payment.captured_amount, Decimal(220))

    def test_process_notification_before_order_id_is_stored(self):
        """PayU can notify before create_order saved the order id: match extOrderId."""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.assertEqual(
            self._notify(self._completed_order("9999", "other_token")).status_code,
            500,
        )
        self.assertEqual(self.payment.status, PaymentStatus.WAITING)
        ret_val = self._notify(self._completed_order("9999", "bar_token"))
        self.assertEqual(ret_val.content, b"ok")
        self.assertEqual(self.payment.status, PaymentStatus.CONFIRMED)

    def test_process_notification_compares_signature_in_constant_time(self):
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        with patch(
            "payments_payu.provider.hmac.compare_digest", return_value=False
        ) as compare:
            ret_val = self._notify({"order": {"status": "COMPLETED"}})
        compare.assert_called_once()
        self.assertEqual(ret_val.status_code, 500)

    def test_process_notification_non_ascii_signature_is_refused(self):
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        mocked_request = MagicMock()
        mocked_request.body = json.dumps(
            self._completed_order("1234", "bar_token")
        ).encode("utf8")
        mocked_request.META = {
            "CONTENT_TYPE": "application/json",
            "HTTP_OPENPAYU_SIGNATURE": "signature=é;algorithm=MD5",
        }
        ret_val = self.provider.process_data(
            payment=self.payment, request=mocked_request
        )
        self.assertEqual(ret_val.status_code, 500)
        self.assertEqual(self.payment.status, PaymentStatus.WAITING)

    def test_process_notification_of_another_order_logs_ids_without_token(self):
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.transaction_id = "1234"
        self.payment.save()
        with self.assertLogs("payments_payu.provider", level="WARNING") as logs:
            self._notify(self._completed_order("9999", "other_token"))
        (message,) = logs.output
        self.assertIn("9999", message)
        self.assertIn("payment 1 ", message)
        self.assertNotIn("other_token", message)

    def _create_order_with_existing_payu_order(
        self, lookup, auto_renew=False, extra_data=None
    ):
        """Call create_order for a payment that already has a PayU order.

        ``lookup`` is the mocked GET /orders/{id} response body (or an
        exception instance to raise). Returns (create_order result, mocked
        requests.post) so tests can assert whether a new order was created.
        """
        self.payment.transaction_id = "EXISTING_ORDER"
        if extra_data is not None:
            self.payment.extra_data = json.dumps(extra_data)
        self.payment.save()
        with patch("requests.get") as mocked_get, patch("requests.post") as mocked_post:
            if isinstance(lookup, Exception):
                mocked_get.side_effect = lookup
            else:
                get = MagicMock()
                get.text = json.dumps(lookup)
                get.status_code = 200
                mocked_get.return_value = get
            post = MagicMock()
            post.text = json.dumps(
                {
                    "status": {"statusCode": "SUCCESS"},
                    "redirectUri": "http://fresh-order.example",
                    "orderId": "FRESH_ORDER",
                }
            )
            post.status_code = 200
            mocked_post.return_value = post
            result = self.provider.create_order(
                self.payment,
                self.provider.get_processor(self.payment),
                auto_renew=auto_renew,
            )
        return result, mocked_post

    def test_create_order_existing_completed_order_not_recreated(self):
        """A duplicate create_order for a captured PayU order is a no-op.

        The production race: the browser re-POSTs while the webhook already
        confirmed the payment. Creating a second order would burn the
        single-use token; the user is sent back to the payment page instead.
        """
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        result, mocked_post = self._create_order_with_existing_payu_order(
            {"orders": [{"status": "COMPLETED"}]}
        )
        self.assertEqual(result, "")
        mocked_post.assert_not_called()

    def test_create_order_existing_completed_order_auto_renew_success(self):
        """The auto-renewal path reports success for an already captured order."""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        result, mocked_post = self._create_order_with_existing_payu_order(
            {"orders": [{"status": "COMPLETED"}]}, auto_renew=True
        )
        self.assertEqual(result, "success")
        mocked_post.assert_not_called()

    def test_create_order_existing_pending_order_reserves_continuation(self):
        """An in-flight PayU order re-serves its stored continuation URL."""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        result, mocked_post = self._create_order_with_existing_payu_order(
            {"orders": [{"status": "PENDING"}]},
            extra_data={"3ds_url": "http://3ds.example/continue"},
        )
        self.assertEqual(result, "http://3ds.example/continue")
        mocked_post.assert_not_called()

    def test_create_order_existing_canceled_order_creates_fresh_one(self):
        """A finally dead PayU order lets a retry create a fresh order."""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        result, mocked_post = self._create_order_with_existing_payu_order(
            {"orders": [{"status": "CANCELED"}]}
        )
        self.assertEqual(result, "http://fresh-order.example")
        mocked_post.assert_called_once()

    def test_create_order_existing_order_lookup_failure_serves_stored_redirect(self):
        """A failed order lookup must not fall through to a duplicate create.

        Serving the stored pay-by-link redirect keeps the user on the
        existing order; only a confirmed-dead order may be recreated.
        """
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        result, mocked_post = self._create_order_with_existing_payu_order(
            requests.exceptions.ConnectionError("payu down"),
            extra_data={"card_response": {"redirectUri": "http://paybylink.example"}},
        )
        self.assertEqual(result, "http://paybylink.example")
        mocked_post.assert_not_called()

    def test_process_notification_rejected_stores_transaction_detail(self):
        """A rejection stores the PayU transaction detail for diagnostics.

        The CANCELED notification carries no reason; the transaction detail
        (paymentFlow + card response codes) is the only record of why the
        payment was declined.
        """
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.transaction_id = "1234"
        self.payment.save()
        with patch("requests.get") as mocked_get:
            get = MagicMock()
            get.text = json.dumps(
                {
                    "transactions": [
                        {
                            "payMethod": {"value": "c"},
                            "paymentFlow": "GOOGLE_PAY",
                            "card": {
                                "cardData": {
                                    "cardResponseCodeDesc": "114 - 3ds authentication error (global)"
                                }
                            },
                        }
                    ]
                }
            )
            get.status_code = 200
            mocked_get.return_value = get
            ret_val = self._notify_canceled()
        self.assertEqual(ret_val.content, b"ok")
        self.assertEqual(self.payment.status, PaymentStatus.REJECTED)
        detail = json.loads(self.payment.extra_data)["rejection_transaction"]
        self.assertEqual(detail["paymentFlow"], "GOOGLE_PAY")
        self.assertEqual(
            detail["card"]["cardData"]["cardResponseCodeDesc"],
            "114 - 3ds authentication error (global)",
        )

    def test_process_notification_rejected_with_no_transactions(self):
        """An empty transaction list simply stores no rejection detail."""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.transaction_id = "1234"
        self.payment.save()
        with patch("requests.get") as mocked_get:
            get = MagicMock()
            get.text = json.dumps({"transactions": []})
            get.status_code = 200
            mocked_get.return_value = get
            ret_val = self._notify_canceled()
        self.assertEqual(ret_val.content, b"ok")
        self.assertEqual(self.payment.status, PaymentStatus.REJECTED)
        self.assertNotIn("rejection_transaction", json.loads(self.payment.extra_data))

    def test_process_notification_rejected_survives_fetch_failure(self):
        """A failing transaction-detail fetch must not break the rejection ack."""
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.transaction_id = "1234"
        self.payment.save()
        with patch("requests.get") as mocked_get:
            mocked_get.side_effect = requests.ConnectionError("boom")
            with self.assertLogs("payments_payu.provider", level="WARNING"):
                ret_val = self._notify_canceled()
        self.assertEqual(ret_val.content, b"ok")
        self.assertEqual(self.payment.status, PaymentStatus.REJECTED)
        self.assertNotIn("rejection_transaction", json.loads(self.payment.extra_data))

    def _notify_canceled_with_card_response(self, payment_flow, card_response_code):
        self.set_up_provider(
            True, True, get_refund_description=lambda payment, amount: "test"
        )
        self.payment.transaction_id = "1234"
        self.payment.save()
        with patch("requests.get") as mocked_get:
            get = MagicMock()
            get.text = json.dumps(
                {
                    "transactions": [
                        {
                            "paymentFlow": payment_flow,
                            "card": {
                                "cardData": {
                                    "cardResponseCode": card_response_code,
                                    "cardResponseCodeDesc": f"{card_response_code} - x",
                                }
                            },
                        }
                    ]
                }
            )
            get.status_code = 200
            mocked_get.return_value = get
            ret_val = self._notify_canceled()
        self.assertEqual(ret_val.content, b"ok")
        self.assertEqual(self.payment.status, PaymentStatus.REJECTED)

    def test_stored_card_declined_as_dead_invalidates_renew_token(self):
        """PayU says these declines will never be approved on this card data
        (closed account, fraud, expired or inactive card, pick-up card) -
        retrying the stored token only collects scheme retry fees."""
        for code in ["SAC", "SPF", "132", "ST5", "S54", "S04", "S43", "ST8"]:
            with self.subTest(code=code):
                self.payment.renew_token_invalidated = False
                self._notify_canceled_with_card_response(
                    "ONE_CLICK_CARD_RECURRING", code
                )
                self.assertIs(self.payment.renew_token_invalidated, True)

    def test_stored_card_declined_for_funds_keeps_renew_token(self):
        """Insufficient funds is worth retrying - 44 % of such renewals
        recover on a later attempt with the same card."""
        self._notify_canceled_with_card_response("ONE_CLICK_CARD_RECURRING", "S51")
        self.assertIs(self.payment.renew_token_invalidated, False)

    def test_new_card_declined_as_dead_keeps_renew_token(self):
        """A card typed into the widget is not the stored one: its decline
        says nothing about the token the renewals use."""
        self._notify_canceled_with_card_response("FIRST_ONE_CLICK_CARD", "S54")
        self.assertIs(self.payment.renew_token_invalidated, False)

    @contextlib.contextmanager
    def _patch_refund(
        self,
        base_payu_url,
        order_id,
        access_token,
        currency_code,
        description,
        response_body,
        amount=None,
        ext_refund_id=None,
    ):
        requests_post_patch = patch(
            "requests.post",
            return_value=MagicMock(status_code=200, text=json.dumps(response_body)),
        )
        with requests_post_patch as requests_post_mock:
            yield requests_post_mock
            for requests_post_mock_call in requests_post_mock.call_args_list:
                requests_post_mock_call_data_actual_json = (
                    requests_post_mock_call.kwargs.pop("data")
                )
                self.assertEqual(
                    requests_post_mock_call.args,
                    (f"{base_payu_url}/api/v2_1/orders/{order_id}/refunds",),
                )
                self.assertEqual(
                    requests_post_mock_call.kwargs,
                    {
                        "headers": {
                            "Authorization": f"Bearer {access_token}",
                            "Content-Type": "application/json",
                        },
                        "timeout": REQUEST_TIMEOUT,
                    },
                )
                requests_post_mock_call_data_expected = {
                    "refund": {
                        "currencyCode": currency_code,
                        "description": description,
                    }
                }
                if amount is not None:
                    requests_post_mock_call_data_expected["refund"]["amount"] = amount
                if ext_refund_id is not None:
                    requests_post_mock_call_data_expected["refund"][
                        "extRefundId"
                    ] = ext_refund_id
                self.assertEqual(
                    json.loads(requests_post_mock_call_data_actual_json),
                    requests_post_mock_call_data_expected,
                )

    def test_buyer_language(self):
        self.set_up_provider(
            True,
            False,
            get_refund_description=lambda payment, amount: "test",
            get_buyer_language=lambda payment: "pl",
        )
        with patch("requests.post", return_value=MagicMock(text="{}")) as mocked_post:
            with self.assertRaises(RedirectNeeded):
                self.provider.get_form(payment=self.payment)

            mocked_post.assert_called_once_with(
                "http://mock.url/api/v2_1/orders/",
                allow_redirects=False,
                data=JSONEquals(
                    {
                        "buyer": {
                            "email": "foo@bar.com",
                            "language": "pl",
                            "lastName": "Bar",
                            "firstName": "Foo",
                            "phone": None,
                        },
                        "description": "payment",
                        "totalAmount": 22000,
                        "merchantPosId": "123abc",
                        "customerIp": "123",
                        "notifyUrl": "https://example.com/process_url/token",
                        "extOrderId": "bar_token",
                        "products": [
                            {
                                "currency": "USD",
                                "name": "foo",
                                "quantity": 10,
                                "unitPrice": 2000,
                                "subUnit": 100,
                            }
                        ],
                        "continueUrl": "http://foo_succ.com",
                        "currencyCode": "USD",
                    },
                ),
                headers={
                    "Authorization": "Bearer test_access_token",
                    "Content-Type": "application/json",
                },
                timeout=REQUEST_TIMEOUT,
            )


MAINTENANCE_PAGE = "<html><head><title>PayU - System maintenance</title></head></html>"


def mock_response(status_code, text):
    response = MagicMock()
    response.status_code = status_code
    response.text = text
    return response


class TestPayuUnavailable(TestCase):
    """PayU outages (maintenance page, 5xx, network errors) raise PayuUnavailableError."""

    def make_provider(self):
        return PayuProvider(
            client_secret=SECRET,
            second_key=SECOND_KEY,
            pos_id=POS_ID,
            base_payu_url="http://mock.url/",
            get_refund_description=lambda payment, amount: "test",
        )

    def test_init_does_not_contact_payu(self):
        with patch("requests.post") as mocked_post:
            mocked_post.return_value = mock_response(503, MAINTENANCE_PAGE)
            provider = self.make_provider()
        mocked_post.assert_not_called()
        self.assertIsNone(provider.token)

    def test_access_token_is_fetched_on_first_api_call_only(self):
        provider = self.make_provider()
        with patch("requests.post") as mocked_post, patch("requests.get") as mocked_get:
            mocked_post.return_value = mock_response(
                200, '{"access_token": "lazy_token"}'
            )
            mocked_get.return_value = mock_response(200, "{}")
            provider.get_paymethod_tokens()
            provider.get_paymethod_tokens()
        mocked_post.assert_called_once()
        mocked_get.assert_called_with(
            "http://mock.url/api/v2_1/paymethods/",
            headers={
                "Authorization": "Bearer lazy_token",
                "Content-Type": "application/json",
            },
            timeout=REQUEST_TIMEOUT,
        )

    def test_maintenance_page_from_auth_endpoint(self):
        provider = self.make_provider()
        for status_code in (200, 503):
            with self.subTest(status_code=status_code), patch(
                "requests.post"
            ) as mocked_post:
                mocked_post.return_value = mock_response(status_code, MAINTENANCE_PAGE)
                with self.assertRaises(PayuUnavailableError) as context:
                    provider.get_access_token(POS_ID, SECRET)
                self.assertEqual(context.exception.status_code, status_code)
                self.assertIn("System maintenance", context.exception.body)

    def test_unavailable_body_excerpt_is_short(self):
        provider = self.make_provider()
        with patch("requests.post") as mocked_post:
            mocked_post.return_value = mock_response(503, "x" * 10000)
            with self.assertRaises(PayuUnavailableError) as context:
                provider.get_access_token(POS_ID, SECRET)
        self.assertEqual(len(context.exception.body), 200)

    def test_auth_server_error_with_json_body_is_unavailable(self):
        provider = self.make_provider()
        with patch("requests.post") as mocked_post:
            mocked_post.return_value = mock_response(500, '{"status": 500}')
            with self.assertRaises(PayuUnavailableError):
                provider.get_access_token(POS_ID, SECRET)

    def test_auth_rejection_is_not_unavailable(self):
        provider = self.make_provider()
        with patch("requests.post") as mocked_post:
            mocked_post.return_value = mock_response(401, '{"error": "invalid_client"}')
            with self.assertRaises(PayuApiError) as context:
                provider.get_access_token(POS_ID, SECRET)
        self.assertNotIsInstance(context.exception, PayuUnavailableError)

    def test_network_errors_are_unavailable(self):
        provider = self.make_provider()
        for error in (requests.ConnectionError("refused"), requests.Timeout("slow")):
            with self.subTest(error=error), patch("requests.post", side_effect=error):
                with self.assertRaises(PayuUnavailableError):
                    provider.get_access_token(POS_ID, SECRET)

    def test_post_request_maintenance_page(self):
        provider = self.make_provider()
        provider.token = "cached_token"
        with patch("requests.post") as mocked_post:
            mocked_post.return_value = mock_response(503, MAINTENANCE_PAGE)
            with self.assertRaises(PayuUnavailableError) as context:
                provider.post_request("http://mock.url/api/v2_1/orders/")
        self.assertEqual(context.exception.status_code, 503)

    def test_post_request_token_refresh_during_maintenance(self):
        provider = self.make_provider()
        provider.token = "expired_token"
        with patch("requests.post") as mocked_post:
            mocked_post.side_effect = [
                mock_response(401, '{"error": "invalid_token"}'),
                mock_response(503, MAINTENANCE_PAGE),
            ]
            with self.assertRaises(PayuUnavailableError):
                provider.post_request("http://mock.url/api/v2_1/orders/", data="{}")

    def test_post_request_network_error(self):
        provider = self.make_provider()
        provider.token = "cached_token"
        with patch("requests.post", side_effect=requests.Timeout("slow")):
            with self.assertRaises(PayuUnavailableError):
                provider.post_request("http://mock.url/api/v2_1/orders/", "{}")

    def test_delete_card_token_maintenance_page(self):
        provider = self.make_provider()
        with patch("requests.post") as mocked_post, patch(
            "requests.delete"
        ) as mocked_delete:
            mocked_post.return_value = mock_response(200, '{"access_token": "t"}')
            mocked_delete.return_value = mock_response(503, MAINTENANCE_PAGE)
            with self.assertRaises(PayuUnavailableError):
                provider.delete_card_token("FOO_TOKEN", "42", "buyer@example.com")

    def test_delete_card_token_network_error(self):
        provider = self.make_provider()
        with patch("requests.post") as mocked_post, patch(
            "requests.delete", side_effect=requests.ConnectionError("down")
        ):
            mocked_post.return_value = mock_response(200, '{"access_token": "t"}')
            with self.assertRaises(PayuUnavailableError):
                provider.delete_card_token("FOO_TOKEN", "42", "buyer@example.com")

    def test_delete_card_token_trusted_merchant_refused(self):
        """A POS without the trusted_merchant grant fails at authorization."""
        provider = self.make_provider()
        with patch("requests.post") as mocked_post, patch(
            "requests.delete"
        ) as mocked_delete:
            mocked_post.return_value = mock_response(
                400, '{"error": "unauthorized_client"}'
            )
            with self.assertRaises(PayuApiError):
                provider.delete_card_token("FOO_TOKEN", "42", "buyer@example.com")
        mocked_delete.assert_not_called()

    def test_get_paymethod_tokens_refreshes_expired_access_token(self):
        provider = self.make_provider()
        provider.token = "expired_token"
        with patch("requests.post") as mocked_post, patch("requests.get") as mocked_get:
            mocked_post.return_value = mock_response(
                200, '{"access_token": "fresh_token"}'
            )
            mocked_get.side_effect = [
                mock_response(401, '{"error": "invalid_token"}'),
                mock_response(200, '{"cardTokens": []}'),
            ]
            self.assertEqual(provider.get_paymethod_tokens(), {"cardTokens": []})
        mocked_get.assert_called_with(
            "http://mock.url/api/v2_1/paymethods/",
            headers={
                "Authorization": "Bearer fresh_token",
                "Content-Type": "application/json",
            },
            timeout=REQUEST_TIMEOUT,
        )

    def test_reject_order_refreshes_expired_access_token(self):
        provider = self.make_provider()
        provider.token = "expired_token"
        payment = Payment()
        payment.transaction_id = "1234"
        success = mock_response(200, '{"status": {"statusCode": "SUCCESS"}}')
        with patch("requests.post") as mocked_post, patch(
            "requests.delete"
        ) as mocked_delete:
            mocked_post.return_value = mock_response(
                200, '{"access_token": "fresh_token"}'
            )
            mocked_delete.side_effect = [
                mock_response(401, '{"error": "invalid_token"}'),
                success,
                success,
            ]
            self.assertTrue(provider.reject_order(payment))
        self.assertEqual(mocked_delete.call_count, 3)
        self.assertEqual(payment.status, PaymentStatus.REJECTED)

    def test_reject_order_network_error(self):
        provider = self.make_provider()
        provider.token = "cached_token"
        payment = Payment()
        payment.transaction_id = "1234"
        with patch("requests.delete", side_effect=requests.ConnectionError("down")):
            with self.assertRaises(PayuUnavailableError):
                provider.reject_order(payment)

    def test_existing_order_lookup_refreshes_expired_access_token(self):
        """A stale token must not hide that the existing order is dead."""
        provider = self.make_provider()
        provider.token = "expired_token"
        payment = Payment()
        payment.transaction_id = "EXISTING_ORDER"
        payment.extra_data = json.dumps(
            {"card_response": {"redirectUri": "http://paybylink.example"}}
        )
        with patch("requests.post") as mocked_post, patch("requests.get") as mocked_get:
            mocked_post.return_value = mock_response(
                200, '{"access_token": "fresh_token"}'
            )
            mocked_get.side_effect = [
                mock_response(401, '{"error": "invalid_token"}'),
                mock_response(200, '{"orders": [{"status": "CANCELED"}]}'),
            ]
            self.assertIsNone(
                provider._redirect_for_existing_order(payment, auto_renew=False)
            )
        self.assertEqual(provider.token, "fresh_token")

    def test_delete_card_token_rejection_carries_payu_answer(self):
        """PayU's answer to a client_credentials token (measured on production)."""
        body = (
            '{"status":{"statusCode":"ERROR_VALUE_INVALID","code":"8062",'
            '"codeLiteral":"INVALID_AUTH_FOR_THIS_ORDER",'
            '"statusDesc":"Permission denied for given action"}}'
        )
        provider = self.make_provider()
        with patch("requests.post") as mocked_post, patch(
            "requests.delete"
        ) as mocked_delete:
            mocked_post.return_value = mock_response(200, '{"access_token": "t"}')
            mocked_delete.return_value = mock_response(403, body)
            with self.assertRaises(PayuCardTokenNotDeletedError) as cm:
                provider.delete_card_token("FOO_TOKEN", "42", "buyer@example.com")
        self.assertEqual(cm.exception.status_code, 403)
        self.assertEqual(cm.exception.body, body)
        self.assertIn("INVALID_AUTH_FOR_THIS_ORDER", str(cm.exception))

    def test_every_payu_request_has_a_timeout(self):
        """A hanging PayU must not block the web worker forever."""
        provider = self.make_provider()
        payment = Payment()
        payment.transaction_id = "ORDER"
        with patch("requests.post") as mocked_post, patch(
            "requests.get"
        ) as mocked_get, patch("requests.delete") as mocked_delete:
            mocked_post.side_effect = [
                mock_response(200, '{"access_token": "token"}'),
                mock_response(200, '{"status": {"statusCode": "SUCCESS"}}'),
                mock_response(200, '{"access_token": "buyer_token"}'),
            ]
            mocked_get.side_effect = [
                mock_response(200, '{"orders": [{"status": "NEW"}]}'),
                mock_response(200, '{"transactions": []}'),
            ]
            mocked_delete.return_value = mock_response(204, "")
            provider.post_request("http://mock.url/api/v2_1/orders/", data="{}")
            provider._redirect_for_existing_order(payment, auto_renew=False)
            provider._store_rejection_transaction(payment)
            provider.delete_card_token("FOO_TOKEN", "42", "buyer@example.com")
        calls = (
            mocked_post.call_args_list
            + mocked_get.call_args_list
            + mocked_delete.call_args_list
        )
        self.assertEqual(len(calls), 6)
        for call in calls:
            self.assertEqual(call.kwargs.get("timeout"), REQUEST_TIMEOUT, call)

    def test_apple_pay_merchant_validation_has_a_timeout(self):
        provider = self.make_provider()
        provider.apple_pay = {"merchant_id": "merchant.com.test"}
        with patch("requests.post") as mocked_post:
            mocked_post.return_value.json.return_value = {}
            provider.validate_apple_pay_merchant(
                "https://apple-pay-gateway.apple.com/paymentservices/startSession"
            )
        self.assertEqual(mocked_post.call_args.kwargs["timeout"], REQUEST_TIMEOUT)
        self.assertIs(mocked_post.call_args.kwargs["allow_redirects"], False)

    def test_delete_card_token_rejection_pickles(self):
        """Celery and multiprocessing carry the exception through pickle."""
        error = PayuCardTokenNotDeletedError("refused", status_code=403, body="{}")
        copy = pickle.loads(pickle.dumps(error))
        self.assertEqual(copy.status_code, 403)
        self.assertEqual(copy.body, "{}")
        self.assertEqual(str(copy), "refused")
