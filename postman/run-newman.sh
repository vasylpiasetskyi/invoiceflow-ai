#!/usr/bin/env bash
# Run the Postman collection with Newman against a running Compose stack.
#
#   docker compose up -d --wait api        # api, Postgres, MinIO; no worker needed
#   postman/run-newman.sh                  # folders 1-5: auth, upload, read, isolation,
#                                          # review rules
#   postman/run-newman.sh --with-processing   # also folders 6-8: need the worker and Ollama
#
# Creates fresh users for each run (an admin and a viewer in tenant "postman-a", an admin
# in tenant "postman-b") with `invoiceflow create-user` inside the api container, and
# imports the dataset's suppliers and purchase orders into "postman-a" for the checks.
# Needs Node.js (npx). BASE_URL defaults to http://localhost:${API_PORT:-8000}.
set -euo pipefail

cd "$(dirname "$0")/.."

NEWMAN_VERSION="6.2.1"
BASE_URL="${BASE_URL:-http://localhost:${API_PORT:-8000}}"

folders=(
  --folder "1. Health and auth"
  --folder "2. Upload"
  --folder "3. Read and export"
  --folder "4. Tenant isolation"
  --folder "5. Review rules"
)
if [[ "${1:-}" == "--with-processing" ]]; then
  folders=()  # the whole collection, in order
fi

run_id="$(date +%s)-$RANDOM"

new_key() {
  # create-user prints the key on its last line.
  docker compose exec -T api invoiceflow create-user \
    --email "postman-$1-$run_id@example.com" --role "$2" --tenant "$3" | tail -n 1
}

admin_key="$(new_key admin admin postman-a)"
viewer_key="$(new_key viewer viewer postman-a)"
other_key="$(new_key other admin postman-b)"

# The image holds no dataset files: copy the master data in, import it (idempotent).
master="evals/dataset/v1"
for file in suppliers.json purchase_orders.json; do
  docker compose cp "$master/$file" "api:/tmp/$file"
done
docker compose exec -T api invoiceflow import-master-data --tenant postman-a \
  --suppliers /tmp/suppliers.json --purchase-orders /tmp/purchase_orders.json

npx --yes "newman@$NEWMAN_VERSION" run postman/InvoiceFlow.postman_collection.json \
  --environment postman/local.postman_environment.json \
  --env-var "baseUrl=$BASE_URL" \
  --env-var "adminKey=$admin_key" \
  --env-var "viewerKey=$viewer_key" \
  --env-var "otherTenantKey=$other_key" \
  --working-dir . \
  "${folders[@]}"
