"""调度作业的业务结果，兼容已有计数和字典返回值。"""
from dataclasses import dataclass


@dataclass(frozen=True)
class JobResult:
    ok: bool | None  # None 表示仅调度唤醒，保留上次业务执行结果
    error: str = ""

    @classmethod
    def from_return(cls, result: object) -> "JobResult":
        if isinstance(result, cls):
            return result
        if not isinstance(result, dict):
            return cls(True)
        status = str(result.get("status", "")).lower()
        failures = result.get("failed")
        if failures or status in {"failed", "error", "partial"} or result.get("ok") is False:
            detail = result.get("reason") or result.get("error") or failures or status or "执行失败"
            return cls(False, f"业务失败 {detail}"[:255])
        if status in {"skipped", "disabled", "idle"} or result.get("ran") == [] or result.get("due") == 0:
            return cls(None)
        return cls(True)
