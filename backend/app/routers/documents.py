# backend/app/routers/documents.py

import os
from pathlib import Path
from datetime import datetime
from typing import List
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel

# 定义表现给前端的文档模型
class Document(BaseModel):
    filename: str
    size: int
    upload_time: str

# 使用本地路径
ROOT_DIR = Path(__file__).resolve().parents[3]
DATA_DIR = ROOT_DIR / "backend" / "data" / "public" / "documents"
router = APIRouter(prefix="/documents", tags=["documents"])


@router.get("", response_model=List[Document])
async def list_documents():
    """列出所有文档（前端页面用来渲染列表）"""
    if not DATA_DIR.exists():
        return []
    docs = []
    for fname in os.listdir(DATA_DIR):
        fpath = DATA_DIR / fname
        if not fpath.is_file():
            continue
        stat = fpath.stat()
        docs.append(Document(
            filename=fname,
            size=stat.st_size,
            upload_time=datetime.fromtimestamp(stat.st_mtime).isoformat()
        ))
    return docs


@router.get("/download", summary="通过 ?filename= 下载文档")
async def download_document(
    filename: str = Query(..., description="文件名，会自动解码")
):
    """
    下载指定文件（查询参数方式，支持中文/空格/引号）。
    """
    normalized = filename.replace("\\", "/")
    safe_name = Path(normalized).name
    if not safe_name or safe_name in {".", ".."} or safe_name != normalized:
        raise HTTPException(status_code=400, detail="非法文件名")

    data_root = DATA_DIR.resolve()
    file_path = (data_root / safe_name).resolve()
    if not file_path.is_relative_to(data_root):
        raise HTTPException(status_code=403, detail="无权访问该路径")

    # 1. 先检查文件是否存在
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="文件不存在或已移除")

    # 2. 返回文件流
    return FileResponse(
        path=str(file_path),
        media_type="application/octet-stream",
        filename=safe_name
    )
