"""HTTP-layer error types shared by the storage and server modules."""


class ApiError(Exception):
    """An error that maps directly to an HTTP response."""

    def __init__(self, status: int, code: str, message: str, details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or []

    def to_payload(self) -> dict:
        payload = {
            "ok": False,
            "error": {
                "code": self.code,
                "message": self.message,
            },
        }
        if self.details:
            payload["error"]["details"] = self.details
        return payload


class OrderConflict(ApiError):
    def __init__(self, order_no: str, existing_version: int):
        super().__init__(
            409,
            "ORDER_CONTENT_CONFLICT",
            f"单号 {order_no!r} 已用于不同内容的批次；同号原样重交才会返回原版号",
            details=[
                {
                    "order_no": order_no,
                    "existing_version": existing_version,
                    "hint": "请使用新的单号提交不同内容，或原样重交原请求",
                }
            ],
        )
        self.existing_version = existing_version
