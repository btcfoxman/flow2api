"""Expose generated media only, never browser profiles underneath tmp/."""
from pathlib import Path
from fastapi import HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import RedirectResponse


class MediaStaticFiles(StaticFiles):
    def __init__(self, *args, result_storage=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.result_storage = result_storage

    async def get_response(self, path, scope):
        filename = Path(path)
        if ('/' in path or '\\' in path or filename.name.startswith('.')
                or filename.suffix.lower() not in {
                    '.mp4', '.mov', '.webm', '.mkv', '.m4v', '.png', '.jpg', '.jpeg',
                    '.webp', '.gif', '.avif', '.bmp'}
                or (Path(self.directory) / path).is_symlink()):
            raise HTTPException(status_code=404)
        response = await super().get_response(path, scope)
        if (self.result_storage is not None and self.result_storage.enabled
                and scope["method"] == "GET" and response.status_code in {200, 206, 304}):
            from ..services.s3_center import ResultStorageError
            try:
                url = await self.result_storage.upload_file(Path(self.directory) / path)
                return RedirectResponse(url, status_code=307, headers={"Cache-Control": "no-store"})
            except ResultStorageError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from None
        return response
