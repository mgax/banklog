from typing import Any

import httpx

BASE_URL = "https://bankaccountdata.gocardless.com/api/v2/"


class GoCardlessError(Exception):
    def __init__(self, message: str, response: httpx.Response | None = None):
        super().__init__(message)
        self.response = response

    def dump(self) -> dict:
        """The failed request and response, for the raw responses repo."""
        if self.response is None:
            return {}
        try:
            body = self.response.json()
        except ValueError:
            body = self.response.text
        return {
            "request": f"{self.response.request.method} {self.response.request.url.path}",
            "status": self.response.status_code,
            "headers": {k: v for k, v in self.response.headers.items() if "ratelimit" in k.lower()},
            "body": body,
        }


class RateLimited(GoCardlessError):
    pass


class GoCardless:
    def __init__(self, secret_id: str, secret_key: str, client: httpx.Client | None = None):
        self.secret_id = secret_id
        self.secret_key = secret_key
        self.client = client or httpx.Client(base_url=BASE_URL, timeout=120)
        self._token: str | None = None
        self.last_ratelimit: dict[str, str] = {}

    def _request(self, method: str, path: str, **kwargs) -> Any:
        if self._token is None:
            self._token = self._post_unauthenticated(
                "token/new/", {"secret_id": self.secret_id, "secret_key": self.secret_key}
            )["access"]
        resp = self.client.request(method, path, headers={"Authorization": f"Bearer {self._token}"}, **kwargs)
        self.last_ratelimit = {k: v for k, v in resp.headers.items() if "ratelimit" in k.lower()}
        return self._check(method, path, resp)

    def _post_unauthenticated(self, path: str, body: dict) -> dict:
        return self._check("POST", path, self.client.post(path, json=body))

    def _check(self, method: str, path: str, resp: httpx.Response) -> Any:
        if resp.status_code == 429:
            raise RateLimited(f"{method} {path}: rate limited: {resp.text}", resp)
        if resp.is_error:
            raise GoCardlessError(f"{method} {path}: HTTP {resp.status_code}: {resp.text}", resp)
        return resp.json()

    def institutions(self, country: str) -> list[dict]:
        return self._request("GET", "institutions/", params={"country": country})

    def institution(self, institution_id: str) -> dict:
        return self._request("GET", f"institutions/{institution_id}/")

    def create_agreement(self, institution_id: str, max_historical_days: int, access_valid_for_days: int) -> dict:
        return self._request(
            "POST",
            "agreements/enduser/",
            json={
                "institution_id": institution_id,
                "max_historical_days": max_historical_days,
                "access_valid_for_days": access_valid_for_days,
                "access_scope": ["balances", "details", "transactions"],
            },
        )

    def create_requisition(self, institution_id: str, agreement_id: str, redirect: str, reference: str) -> dict:
        return self._request(
            "POST",
            "requisitions/",
            json={
                "institution_id": institution_id,
                "agreement": agreement_id,
                "redirect": redirect,
                "reference": reference,
            },
        )

    def requisition(self, requisition_id: str) -> dict:
        return self._request("GET", f"requisitions/{requisition_id}/")

    def account_details(self, account_id: str) -> dict:
        return self._request("GET", f"accounts/{account_id}/details/")

    def transactions(self, account_id: str, date_from: str | None = None) -> dict:
        params = {"date_from": date_from} if date_from else {}
        return self._request("GET", f"accounts/{account_id}/transactions/", params=params)
