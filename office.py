"""
Advanced OOXML Document Optimizer (.docx, .xlsx, .pptx)
Очистка структуры, медиа, XML и умная перепаковка ZIP.
Совместим с MS Office 2010+, LibreOffice, Google Docs.
"""
from __future__ import annotations
import io, json, os, re, shutil, tempfile, zipfile
from pathlib import Path
from typing import Dict, Optional
from PIL import Image
from compressor.utils import logger, stream_sha256, register_temp, save_metadata
from compressor import config

def _is_ooxml(filepath: Path) -> bool:
    try:
        with zipfile.ZipFile(filepath, 'r') as z:
            return '[Content_Types].xml' in z.namelist()
    except Exception:
        return False

def _optimize_image(img_data: bytes, ext: str, lossy: bool, aggressive: bool) -> bytes:
    try:
        img = Image.open(io.BytesIO(img_data))
        out = io.BytesIO()
        ext_lower = ext.lower()
        if aggressive and img.size[0] > 1200:
            img.thumbnail((1200, 1200), Image.Resampling.LANCZOS)
        if ext_lower in ('.jpg', '.jpeg'):
            img.save(out, format='JPEG', quality=75 if lossy else 90, optimize=True, exif=None)
        elif ext_lower == '.png':
            img.save(out, format='PNG', optimize=True, pnginfo=None)
        elif ext_lower == '.webp':
            img.save(out, format='WEBP', quality=80 if lossy else 95, lossless=not lossy, method=6, exif=None)
        else:
            img.save(out, format=img.format or 'PNG', optimize=True, exif=None)
        return out.getvalue()
    except Exception as e:
        logger.debug(f"Image opt skipped: {e}")
        return img_data

def _clean_xml(xml_data: bytes) -> bytes:
    try:
        text = xml_data.decode('utf-8', errors='ignore')
        text = re.sub(r'\s*(?:w:rsid\w*|wp14:anchorId|wp14:editId|mc:Ignorable)="[^"]*"', '', text)
        text = re.sub(r'<[^>]+:metadata[^>]*>.*?</[^>]+:metadata>', '', text, flags=re.DOTALL)
        text = re.sub(r'<[^>]+:(?:core|extended|custom)Properties[^>]*>.*?</[^>]+:\1Properties>', '', text, flags=re.DOTALL)
        text = re.sub(r'>\s+<', '><', text)
        text = re.sub(r'\n\s*\n', '\n', text)
        return text.encode('utf-8')
    except Exception:
        return xml_data

def _clean_structure(tmp_dir: Path) -> int:
    saved = 0
    remove_paths = [
        'docProps/thumbnail.jpeg', 'docProps/thumbnail.png',
        'word/printerSettings/', 'ppt/printerSettings/', 'xl/printerSettings/',
        'customXml/', 'word/webSettings.xml', 'xl/externalLinks/',
        'ppt/handoutMasters/', 'ppt/slideMasters/_rels/'
    ]
    for rel in remove_paths:
        target = tmp_dir / rel
        if target.exists():
            if target.is_dir():
                saved += sum(f.stat().st_size for f in target.rglob('*') if f.is_file())
                shutil.rmtree(target, ignore_errors=True)
            else:
                saved += target.stat().st_size
                target.unlink(missing_ok=True)
    return saved

def optimize_office(
    src: str | Path,
    dst: Optional[str | Path] = None,
    lossy: bool = False,
    aggressive: bool = False,
    verify: bool = True,
    delete_source: bool = False
) -> Dict[str, object]:
    src = Path(src).resolve()
    if not src.exists(): raise FileNotFoundError(f"Файл не найден: {src}")
    if not _is_ooxml(src): raise ValueError(f"{src.name} не является валидным OOXML документом.")
    
    dst = Path(dst).resolve() if dst else src.with_suffix(f".opt{src.suffix}")
    dst.parent.mkdir(parents=True, exist_ok=True)

    result = {
        "original_size": 0, "compressed_size": 0, "ratio": 1.0, 
        "algorithm": "office_optimizer", "entropy": 0.0, 
        "status": "error", "checksum": "", "output_path": str(dst),
        "breakdown": {"structure": 0, "xml": 0, "media": 0}
    }
    local_temps = []

    tmp_dir = Path(tempfile.mkdtemp(dir=dst.parent, prefix="office_opt_"))
    local_temps.append(tmp_dir)
    register_temp(tmp_dir)

    try:
        result["original_size"] = src.stat().st_size
        logger.info(f"📄 Оптимизация Office: {src.name} ({result['original_size']:,}B)")
        
        with zipfile.ZipFile(src, 'r') as z:
            z.extractall(tmp_dir)

        # 1. Очистка структуры (превью, кэш, метаданные)
        result["breakdown"]["structure"] = _clean_structure(tmp_dir)

        # 2. Оптимизация изображений
        media_dirs = [d for d in tmp_dir.rglob('*') if d.is_dir() and d.name == 'media']
        for media_dir in media_dirs:
            for img_path in media_dir.iterdir():
                if img_path.suffix.lower() in ('.png', '.jpg', '.jpeg', '.webp', '.bmp', '.tiff'):
                    orig_data = img_path.read_bytes()
                    opt_data = _optimize_image(orig_data, img_path.suffix, lossy, aggressive)
                    if len(opt_data) < len(orig_data):
                        img_path.write_bytes(opt_data)
                        result["breakdown"]["media"] += len(orig_data) - len(opt_data)

        # 3. Очистка XML
        xml_files = list(tmp_dir.rglob('*.xml'))
        for xml_path in xml_files:
            try:
                orig = xml_path.read_bytes()
                cleaned = _clean_xml(orig)
                if len(cleaned) < len(orig):
                    xml_path.write_bytes(cleaned)
                    result["breakdown"]["xml"] += len(orig) - len(cleaned)
            except Exception: continue

        # 4. Умная перепаковка ZIP
        with zipfile.ZipFile(dst, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as z_out:
            for root, _, files in os.walk(tmp_dir):
                for fname in files:
                    fpath = Path(root) / fname
                    rel = fpath.relative_to(tmp_dir)
                    if fpath.suffix.lower() in ('.jpg', '.jpeg', '.png', '.webp', '.mp4', '.avi'):
                        z_out.write(fpath, rel, compress_type=zipfile.ZIP_STORED)
                    else:
                        z_out.write(fpath, rel)

        result["compressed_size"] = dst.stat().st_size
        result["ratio"] = result["compressed_size"] / result["original_size"]
        logger.info(f"  📊 Breakdown: Struct={result['breakdown']['structure']/1024:.1f}KB | XML={result['breakdown']['xml']/1024:.1f}KB | Media={result['breakdown']['media']/1024:.1f}KB")
        logger.info(f"  📦 Итоговый ratio: {result['ratio']:.4f}")

        if verify:
            logger.info("✅ Проверка целостности...")
            result["checksum"] = stream_sha256(dst, "Optimized")
            with zipfile.ZipFile(dst, 'r') as z:
                if '[Content_Types].xml' not in z.namelist():
                    raise ValueError("Архив повреждён после оптимизации!")
            logger.info("🛡️ OOXML структура валидна.")

        save_metadata(src, dst, result["checksum"])
        result["status"] = "ok"
        logger.info(f"🎉 Готово: {src.name} → {dst.name} | ratio: {result['ratio']:.4f}")

        if delete_source:
            try: src.unlink(); logger.info(f"🗑️ Исходник удалён: {src.name}")
            except Exception as e: logger.warning(f"⚠️ Удаление исходника: {e}")

    except Exception as e:
        logger.error(f"💥 Ошибка оптимизации Office: {e}")
        result["status"] = "error"
    finally:
        for f in local_temps:
            try:
                if f.is_dir(): shutil.rmtree(f, ignore_errors=True)
                else: f.unlink(missing_ok=True)
            except Exception: pass
    return result