# Sample data

`razorpay_payments_export.csv` — 120 rows in the shape of a Razorpay dashboard
payments export, for exercising `arc ingest` without needing a merchant account.

```bash
make ingest FILE=data/samples/razorpay_payments_export.csv
```

Everything in it is synthetic. Email addresses use `example.com`, which RFC 2606
reserves for exactly this purpose, and the `contact` column is a fixed obviously
fake prefix with a sequential tail. Nothing here is ever dialled, emailed or
charged: the importer drops the email column at the boundary and stores only a
SHA-256 digest of the contact.

It is shaped to be awkward on purpose, because a clean file would not test
anything:

- **21 of 120 rows are successful payments.** They must be skipped and counted,
  not treated as recovery opportunities.
- **15 failed rows carry no error detail at all** — every error column blank. These
  must resolve to `no_error_signal` and go to a human. No model is consulted,
  because inferring a root cause from four empty strings is guessing with a bill
  attached.
- **Some rows carry free-form sponsor-bank NACH return text**, which is the case
  the deterministic taxonomy layers cannot parse and the LLM exists for.
- Mixed methods (card, UPI, netbanking, e-mandate) with the instrument columns
  populated only where they apply, as in a real export.

See [docs/DATASET.md](../../docs/DATASET.md) for why the default environment is
synthetic and what would have to be true to replace it with real data.
