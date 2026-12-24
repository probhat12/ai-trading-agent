# Crypto payment provider comparison (India merchant)

Checked: 24 December 2026. Sources are linked at the end.

The product sells a USD 10/month subscription. No provider account was created
and no provider terms were accepted. The staging build uses a local sandbox
driver only (`BILLING_PROVIDER_MODE=sandbox`); any other mode fails at startup.

## Summary

| Provider | India availability | Published fee | API | Webhook security | Sandbox | Fit |
| --- | --- | --- | --- | --- | --- | --- |
| **BTCPay Server** (self-hosted) | No country list; open-source software you host | 0% processor fee; you pay hosting (about USD 10–70/month) and network fees | Greenfield REST API (stores, invoices, webhooks) | HMAC-SHA256 of raw body, `BTCPay-Sig: sha256=...` header (strong) | Testnet and regtest | **Recommended primary** |
| **Cryptomus** (hosted) | Global, markets support for India | 2% for new accounts, negotiable down to 0.4% | Merchant REST API, invoices | MD5 over base64 JSON body combined with API key (weak hash), plus a single source IP allowlist; custodial | Test mode | Hosted fallback |
| **NOWPayments** (hosted) | Terms exclude EU, UK, US, UAE, Russia; India is not excluded, but the provider is not FIU-IND registered | 1% single-currency, 1.5% multi-currency/fixed-rate, volume discounts to 0.3% | REST API, invoices, payouts | HMAC-SHA512, `x-nowpayments-sig` header; non-custodial by default | Separate sandbox host and keys | Possible, more onboarding and KYC risk |
| **Plisio** (hosted) | India not listed in published exclusions | 0.5% gateway API, 1.5% white label | REST API, invoices | Signed callback | Yes | Avoid for now: service suspended after a security incident on 8 Nov 2026 |
| **Coinbase Commerce** | US/Singapore only for merchant accounts; Commerce closed 31 Mar 2026 for new use | About 1% | — | Signed webhooks | — | Not usable for an India merchant |

## Why BTCPay Server is the recommended primary

1. No processor fee. The only cost is hosting and blockchain network fees.
2. No country list and no merchant KYC from the software. The operator still
   must meet Indian tax and reporting duties.
3. Non-custodial: funds go to the merchant wallet.
4. Strong webhook check: HMAC-SHA256 over the raw request body with the
   `BTCPay-Sig` header, compared in constant time.
5. Testnet/regtest support lets the flow be tested without real money.

Trade-offs: the operator must run and back up a server, and must set the
webhook secret and store API key in the staging/production environment.

## Why Cryptomus is the fallback

- Good India coverage and a simple hosted checkout for buyers.
- Fee falls from 2% to 0.4% by negotiation, which matters at low volume.
- Webhook signing uses MD5, so it is weaker than HMAC-SHA256. If adopted,
  also enforce the documented source IP allowlist and re-fetch the invoice by
  ID before activation.

## Why Plisio and Coinbase Commerce are not chosen

- Plisio suspended incoming and outgoing payments after a security incident in
  November 2026.
- Coinbase Commerce is not available to an India-based merchant and was closed
  to new use in March 2026.

## Sandbox implementation in this repository

The `sandbox_btcpay` driver follows the BTCPay contract so a later switch to a
real BTCPay store is a small adapter change:

1. `POST /billing/checkout` creates a local invoice `sbx_<hex>` for 1000 cents
   (USD 10.00). No external HTTP call is made.
2. Activation happens only in `POST /billing/webhooks/btcpay`, which requires a
   valid `BTCPay-Sig` HMAC-SHA256 signature over the raw body, checked with
   `hmac.compare_digest`.
3. `InvoiceSettled` marks the payment verified, extends the subscription by 30
   days from the later of now and the current period end, and writes the 10%
   commission. Delivery IDs are stored so a replay is a no-op.
4. `POST /billing/sandbox/confirm` (sandbox mode only) signs a webhook locally
   and runs the same handler. This is how staging tests complete the flow.

Live activation still needs approval. The service raises a startup error for
any provider mode other than `sandbox`.

## Sources

- BTCPay Server eCommerce integration and webhook signature:
  https://docs.btcpayserver.org/Development/ecommerce-integration-guide
- BTCPay Server FAQ (Greenfield API, webhooks):
  https://docs.btcpayserver.org/FAQ/General
- BTCPay Server vs others (fees, self-hosted, no KYC):
  https://docs.btcpayserver.org/BTCPayVsOthers
- Cryptomus fees: https://cryptomus.com/fees/payment
- Cryptomus webhook verification: https://doc.cryptomus.com/merchant-api/payments/webhook
- NOWPayments fees: https://nowpayments.io/help/about-nowpayments/about/what-are-your-fees
- NOWPayments terms exclusions (summary):
  https://indiealmanac.com/reviews/nowpayments-review
- Provider fee and webhook table (2026):
  https://www.pixelwebsolutions.com/crypto-payment-gateway-api
- India payment gateway overview:
  https://cryptomus.com/blog/top-5-crypto-payment-gateways-in-india
- India regulatory status list:
  https://digitalprahlad.com/best-crypto-payment-gateways-india
- Plisio status: https://plisio.net/en/pricing and
  https://passimpay.io/en/news/best-plisio-alternatives-in-2026-for-accepting-crypto-payments
- Coinbase Commerce status:
  https://nowpayments.io/blog/nowpayments-vs-coinbase
