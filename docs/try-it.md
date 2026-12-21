# Try InvoiceFlow AI on your machine

Three steps; each builds on the one before. Step 1 needs only Docker. Step 2 adds a free local model, step 3 a hosted one. Everything runs on your machine and binds to `127.0.0.1`.

All invoices here are synthetic, generated for this project. Please do not upload real invoices or personal data, here or on a hosted demo.

## 1. Look around (no LLM)

You need Docker with Compose and Git.

```bash
git clone https://github.com/vasylpiasetskyi/invoiceflow-ai.git
cd invoiceflow-ai
cp .env.example .env
docker compose up -d
```

The first start builds the image and takes a few minutes. Then open http://localhost:8000 and click **View demo**.

The demo is 150 synthetic invoices, already processed: Compose runs `invoiceflow seed-demo` once, which replays the answers a local model gave in a recorded eval run, so no LLM is called. You can browse as a read-only viewer:

- the document list, filtered by status: 95 auto-approved, 12 approved, 43 in review;
- an invoice: the PDF next to the fields the model read, each business check with its reasons, why it went to review, and the audit trail;
- the review queue, and the CSV and JSON export.

If the demo list is empty, the seed is still running or failed: `docker compose logs seed-demo` says which.

## 2. Your own uploads, with a local model

Extraction runs in the worker, which calls an LLM through an OpenAI-compatible API. The default is [Ollama](https://ollama.com) on your machine with Qwen 3.5.

1. Install Ollama and pull the model the quality report measured:

   ```bash
   ollama pull qwen3.5:9b
   ```

   With less GPU memory, `qwen3.5:4b` is faster and a little less accurate; set `LLM_MODEL=qwen3.5:4b` in `.env` and run `docker compose up -d` again.

2. Let the containers reach Ollama, and give the model enough context: on Linux, follow [Ollama on Linux](../README.md#ollama-on-linux) in the README (Ollama listens on `127.0.0.1` by default, which containers cannot reach). Docker Desktop on Mac or Windows reaches the host by itself; set `OLLAMA_CONTEXT_LENGTH=8192` for the Ollama app there too. Check it:

   ```bash
   curl http://localhost:8000/ready
   ```

   `"status": "ok"` means the database, storage and the LLM endpoint all answer.

3. Create an admin. It asks for a password (at least 12 characters) twice and prints an API key for Postman:

   ```bash
   docker compose exec -it api invoiceflow create-admin --email you@example.com
   ```

   The admin gets a tenant of its own, `workspace`, kept apart from the demo.

4. Load the synthetic suppliers and purchase orders into it. The PO match and the supplier checks compare each invoice with them; without them every invoice goes to review:

   ```bash
   docker compose exec api invoiceflow import-master-data --tenant workspace \
     --suppliers /app/demo/dataset/suppliers.json \
     --purchase-orders /app/demo/dataset/purchase_orders.json
   ```

5. If you are still in the demo from step 1, click **Sign out** first. Sign in at http://localhost:8000/login, open **Upload**, and drop PDFs from `evals/dataset/v1/documents/`. Some to start with:

   | File | What to expect |
   |---|---|
   | `inv-0001.pdf` | A correct invoice. Review anyway, with the reason "new supplier": the first invoice of a supplier always waits for a person. Approve it, and that supplier's next correct invoice is auto-approved. |
   | `inv-0004.pdf` | The total is not subtotal + tax: the arithmetic check fails. |
   | `inv-0025.pdf` | A line bills 15 units where the purchase order says 12: the PO check fails. |
   | `inv-0006.pdf`, then `inv-0016.pdf` | The second has the same supplier and invoice number as the first: a possible duplicate. |
   | `inv-0002.pdf` | The invoice date is missing. |

   The list updates by itself: `queued`, `processing`, then `auto_approved` or `needs_review`. Open an invoice in review to correct its fields (the checks run again) and approve or reject it.

What to expect from a small local model: on the laptop GPU in the quality report (6 GB), `qwen3.5:9b` took 23 s per invoice at the median and 94 s at p95, and read every field of 90.7% of the invoices right. Most misreads are the supplier tax ID on one layout, and each one failed a check and went to review. The numbers, their confidence intervals and every error are in the [quality report](../evals/reports/2026-12-20-v1-qwen3.5-4b-vs-qwen3.5-9b.md). Synthetic invoices are easier than real ones.

## 3. A hosted model

Any OpenAI-compatible endpoint works. In `.env`:

```bash
LLM_PROVIDER=openai
# The containers use this one; LLM_BASE_URL is for running the app on the host.
LLM_BASE_URL_IN_DOCKER=https://api.openai.com/v1
LLM_MODEL=gpt-6-luna
LLM_API_KEY=<your key>
LLM_REASONING_EFFORT=
LLM_DAILY_SPEND_CAP_USD=1.00
```

Then `docker compose up -d` again, which restarts the worker with the new settings.

- **The spend cap.** Each LLM call is recorded with its cost. Once today's total (UTC) reaches the cap, the worker takes no new jobs: uploads wait in the queue, every page says processing is paused, and work resumes by itself after 00:00 UTC. The job in progress finishes, so the last one can go over by its own cost.
- **Prices.** With a cap set, the worker starts only if the model has a price in [`src/invoiceflow/llm/prices.toml`](../src/invoiceflow/llm/prices.toml). Add your model there if it is missing; without a price its calls would count as free.
- **Your provider's own limit.** Set a monthly limit in the provider's account as well. The cap is the app's guard; only the provider can enforce a hard stop.
- No hosted model has been measured on the dataset yet, so there are no accuracy numbers for one here.

## Reset, stop, remove

```bash
docker compose exec api invoiceflow seed-demo --reset   # reload the demo; deletes every demo document
docker compose stop                                      # stop; the data stays
docker compose down -v                                   # remove the containers and all data
```

## Common problems

| Problem | What to do |
|---|---|
| `/ready` says the LLM is unreachable | Ollama is not running, or listens on `127.0.0.1` only (Linux): see step 2. On Linux, a firewall must allow Docker networks to reach port 11434. |
| Documents stay `queued` | The worker is not running (`docker compose ps`, `docker compose logs worker`), or the spend cap is reached (a banner says so). |
| Many invoices go to review with "the model's answer was not a valid invoice: truncated" | Ollama's context is too small: set `OLLAMA_CONTEXT_LENGTH=8192` on the Ollama server. |
| `port is already allocated` on `docker compose up` | Another program uses a port. Set a free one in `.env`: `API_PORT`, `POSTGRES_PORT`, `MINIO_PORT`, `MINIO_CONSOLE_PORT`, `ADMINER_PORT`. |
| The sign-in page refuses the password | Sign-in is limited per email and address after repeated failures; wait 15 minutes. For a forgotten password: `docker compose exec -it api invoiceflow set-password --email you@example.com`. |
