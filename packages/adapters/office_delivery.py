"""Check the file container before registering a download."""

from pathlib import Path


def validate_artifacts(tool, items):
    """Run inside the resource-bounded worker, before publishing file handles."""
    from zipfile import ZipFile

    from packages.adapters.office_worker import checked_archive

    if tool == "_project_import":
        return  # Extraction preserves even empty files without interpreting them.
    parts = {
        ".xlsx": "xl/workbook.xml",
        ".docx": "word/document.xml",
        ".pptx": "ppt/presentation.xml",
    }
    for item in items:
        path = Path(item["path"])
        ext = Path(item["name"]).suffix.lower()
        try:
            if not path.is_file() or not path.stat().st_size:
                raise ValueError()
            if ext in parts:
                checked_archive(path)
                with ZipFile(path) as archive:
                    for member in ("[Content_Types].xml", parts[ext]):
                        with archive.open(member) as data:
                            if not data.read(1024).strip():
                                raise ValueError()
            elif ext == ".pdf":
                from pypdf import PdfReader

                reader = PdfReader(path)
                if not reader.is_encrypted and len(reader.pages) < 1:
                    raise ValueError()
        except Exception as e:
            raise ValueError(f"产物「{item['name']}」无法按目标格式回读，请检查生成结果。") from e
