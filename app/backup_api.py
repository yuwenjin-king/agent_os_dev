"""Admin API for backup listing, manual creation and isolated verification."""
from fastapi import Header, HTTPException, Request

from . import auth, backup


def install(api, engine, mutate):
    @api.get("/v1/backups")
    def list_backups(request: Request):
        auth.need_platform(request, "admin")
        directory = backup.backup_dir()
        data = backup.load_manifest(directory)
        return {"backups": data["backups"], "last_error": data.get("last_error"),
                "interval_seconds": backup.interval_seconds(),
                "keep_days": backup.keep_days()}

    @api.post("/v1/backups", status_code=201)
    def create_backup(request: Request, idempotency_key: str = Header()):
        ctx = auth.need_platform(request, "admin")
        def operation(c):
            try:
                return backup.create_backup(engine=engine)
            except backup.BackupError as exc:
                raise HTTPException(503, str(exc))
        return mutate(engine, idempotency_key, ["backup.create"], operation, ctx, request.state.id)

    @api.get("/v1/backups/{name}")
    def backup_detail(name: str, request: Request):
        auth.need_platform(request, "admin")
        data = backup.load_manifest()
        for entry in data["backups"]:
            if entry["name"] == name:
                return entry
        raise HTTPException(404, "找不到备份记录")

    @api.post("/v1/backups/{name}/verify")
    def verify_backup(name: str, request: Request, idempotency_key: str = Header()):
        ctx = auth.need_platform(request, "admin")
        result = backup.verify_backup(name)
        return mutate(engine, idempotency_key, ["backup.verify", name],
                      lambda c: result, ctx, request.state.id)
