from pydantic import BaseModel


class CryptoPaymentView(BaseModel):
    payment_id: str
    payment_url: str | None = None
    wallet_address: str | None = None
    network: str | None = None
    amount: str | None = None
    currency: str | None = None
    expires_at: str | None = None
    status: str | None = None


class RedirectUrlSchema(BaseModel):
    redirect_url: str
    purchase_id: str | None = None
    ipgs: list[str] | None = None
    ipg: str | None = None
    crypto: CryptoPaymentView | None = None
