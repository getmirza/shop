from ufaas.services import AccountingClient
from ufaas.wallet import WalletDetailSchema

from server.config import Settings


def _wallets_url() -> str:
    service_origin = Settings.accounting_service_url.rstrip("/")
    return f"{service_origin}/api/accounting/v1/wallets"


async def get_wallets(
    client: AccountingClient,
    *,
    workspace_id: str | None = None,
    user_id: str | None = None,
) -> list[WalletDetailSchema]:
    """List wallets for a workspace (preferred) or legacy user_id filter."""
    params: dict[str, str] = {}
    if workspace_id:
        params["workspace_id"] = workspace_id
    elif user_id:
        # Legacy callers; accounting now owns by workspace_id.
        params["workspace_id"] = user_id
    response = await client.get(url=_wallets_url(), params=params)
    response.raise_for_status()
    wallets: dict[str, object] = response.json()
    return [
        WalletDetailSchema.model_validate(wallet) for wallet in wallets.get("items", [])
    ]


async def get_or_create_user_wallet(
    client: AccountingClient,
    user_id: str,
    *,
    workspace_id: str | None = None,
) -> WalletDetailSchema:
    """Return the default wallet for the workspace, creating one if needed."""
    owner_workspace_id = workspace_id or user_id
    wallets = await get_wallets(client, workspace_id=owner_workspace_id)
    for wallet in wallets:
        if wallet.is_default:
            return wallet
    if wallets:
        return wallets[0]

    response = await client.post(
        url=_wallets_url(),
        json={
            "workspace_id": owner_workspace_id,
            "is_default": True,
        },
    )
    response.raise_for_status()
    return WalletDetailSchema.model_validate(response.json())
