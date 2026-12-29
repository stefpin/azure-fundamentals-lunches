"""Shared helpers for the Lab 12 scripts: connect to Azure Cosmos DB and read request charges.

Authentication
  * Default: Microsoft Entra ID with the identity you are signed in with in the Azure CLI
    (`az login`, or automatically in Azure Cloud Shell). Your identity needs a Cosmos DB
    data-plane role such as "Cosmos DB Built-in Data Contributor" (Lab 12, Task 3).
  * Fallback: an account key in the COSMOS_KEY environment variable. Only use it if Entra ID
    access is blocked for you, and read the trade-off in the lab guide first.

Environment variables
  COSMOS_ENDPOINT   https://<account>.documents.azure.com:443/   (required)
  COSMOS_DATABASE   database name   (default: catalog)
  COSMOS_CONTAINER  container name  (default: products)
  COSMOS_KEY        account key     (optional fallback; never commit or print it)
"""
import os
import sys

DATABASE = os.environ.get("COSMOS_DATABASE", "catalog")
CONTAINER = os.environ.get("COSMOS_CONTAINER", "products")
CONSISTENCY_LEVELS = ["Strong", "BoundedStaleness", "Session", "ConsistentPrefix", "Eventual"]

EXIT_ERROR = 1        # anything unexpected
EXIT_SETUP = 2        # missing package or environment variable
EXIT_SIGNIN = 3       # no Microsoft Entra token: sign in first, waiting doesn't help
EXIT_ACCESS = 4       # signed in, but no data-plane permission (yet): wait and retry


def fail(message, code=EXIT_ERROR):
    print(message, file=sys.stderr)
    sys.exit(code)


def _import_sdk():
    try:
        from azure.cosmos import CosmosClient  # noqa: F401
    except ImportError:
        fail("The Azure Cosmos DB SDK for Python is not installed. Install it with:\n"
             "    pip install --user --upgrade azure-cosmos azure-identity", EXIT_SETUP)
    from azure.cosmos import CosmosClient
    return CosmosClient


def _credential():
    """Return (credential, human-readable description)."""
    key = os.environ.get("COSMOS_KEY", "").strip()
    if key:
        return key, "account key from COSMOS_KEY (fallback mode)"
    try:
        from azure.identity import AzureCliCredential, ChainedTokenCredential, ManagedIdentityCredential
    except ImportError:
        fail("The azure-identity package is not installed. Install it with:\n"
             "    pip install --user --upgrade azure-cosmos azure-identity", EXIT_SETUP)
    try:
        cli = AzureCliCredential(process_timeout=30)
    except TypeError:  # older azure-identity versions have no process_timeout
        cli = AzureCliCredential()
    # Azure CLI sign-in first; in Azure Cloud Shell the managed identity endpoint also acts as you.
    credential = ChainedTokenCredential(cli, ManagedIdentityCredential())
    return credential, "Microsoft Entra ID (your Azure CLI / Cloud Shell sign-in)"


def explain_and_exit(exc):
    """Turn the most common SDK errors into a short, actionable message."""
    status = getattr(exc, "status_code", None)
    name = type(exc).__name__
    lines = [line.strip() for line in str(exc).splitlines() if line.strip()] or [name]
    text = lines[0]
    if name in ("ClientAuthenticationError", "CredentialUnavailableError"):
        details = "\n             ".join(line[:200] for line in lines[:4])
        fail("Could not get a Microsoft Entra token from the Azure CLI.\n"
             "  - Run 'az login --use-device-code' once, finish the sign-in in your browser, and try again.\n"
             "    Cloud Shell signs you in automatically, but that sign-in doesn't cover every kind of token.\n"
             f"  - Details: {details}", EXIT_SIGNIN)
    if status in (401, 403):
        fail(f"Cosmos DB refused the request (HTTP {status}).\n"
             "  - Using Entra ID? Your identity needs the data-plane role 'Cosmos DB Built-in Data Contributor'\n"
             "    on this account (Task 3). New role assignments can take a few minutes to apply: wait and retry.\n"
             "  - Using COSMOS_KEY? Check that the key belongs to this account.\n"
             f"  - Details: {text[:300]}", EXIT_ACCESS)
    if status == 404:
        fail(f"Not found (HTTP 404): check that database '{DATABASE}' and container '{CONTAINER}' exist,\n"
             "and that the id and partition key value you asked for are spelled exactly right.", EXIT_ERROR)
    if status == 400 and "consistency" in text.lower():
        fail("Cosmos DB rejected the consistency level. A client may only ask for the account's default level\n"
             "or a WEAKER one (Strong > BoundedStaleness > Session > ConsistentPrefix > Eventual).\n"
             f"  - Details: {text[:300]}", EXIT_ERROR)
    if name in ("ServiceRequestError", "ServiceResponseError"):
        fail(f"Could not reach the Cosmos DB endpoint. Check COSMOS_ENDPOINT.\n  - Details: {text}", EXIT_ERROR)
    fail(f"{name}: {text[:500]}", EXIT_ERROR)


def connect(consistency=None):
    """Return (client, container, auth_description). Exits with a clear message on failure."""
    CosmosClient = _import_sdk()
    endpoint = os.environ.get("COSMOS_ENDPOINT", "").strip()
    if not endpoint:
        fail("Set COSMOS_ENDPOINT first, for example:\n"
             "    export COSMOS_ENDPOINT=$(az cosmosdb show -g \"$RG\" -n \"$ACCOUNT\" "
             "--query documentEndpoint -o tsv)", EXIT_SETUP)
    credential, description = _credential()
    kwargs = {}
    if consistency:
        kwargs["consistency_level"] = consistency
    try:
        client = CosmosClient(endpoint, credential, **kwargs)
        container = client.get_database_client(DATABASE).get_container_client(CONTAINER)
    except Exception as exc:  # pylint: disable=broad-except
        explain_and_exit(exc)
    return client, container, description


def account_default_consistency(client):
    """Best effort: the account's default consistency level, or None if the SDK doesn't expose it."""
    try:
        account = client.get_database_account()
        policy = getattr(account, "ConsistencyPolicy", None) or {}
        return policy.get("defaultConsistencyLevel")
    except Exception:  # pylint: disable=broad-except
        return None


class Receipt:
    """The price of one operation in request units (RU), read from the responses themselves.

    Pass it to the SDK as response_hook: the SDK calls it with the headers of every response that
    belongs to the operation. The client also keeps a shared copy of the latest headers, but a
    background request can overwrite that copy, so this class doesn't use it.
    """

    def __init__(self):
        self.headers = []
        self.charge = 0.0

    def __call__(self, headers, result=None):
        if hasattr(result, "by_page"):  # older SDK versions call the hook once before the first request
            return
        headers = {str(name).lower(): value for name, value in (headers or {}).items()}
        self.headers.append(headers)
        try:
            self.charge += float(headers.get("x-ms-request-charge", 0) or 0)
        except (TypeError, ValueError):
            pass


def rupiah(value):
    try:
        return "Rp " + f"{int(value):,}".replace(",", ".")
    except (TypeError, ValueError):
        return str(value)
