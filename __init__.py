import os
import io
import sys
import queue
import threading
import tempfile
import subprocess
import torch
import numpy as np
from PIL import Image, ImageOps
import nodes

try:
    import piexif
except ImportError:
    piexif = None

try:
    import rawpy
except Exception:
    try:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "rawpy", "piexif"])
        import rawpy
    except Exception:
        rawpy = None


# Фоновый поток для последовательной записи метаданных (чтобы не тормозить ComfyUI и не создавать гонку файлов)
_META_QUEUE = queue.Queue()
_WORKER_STARTED = False
_WORKER_LOCK = threading.Lock()


def _metadata_worker():
    while True:
        task = _META_QUEUE.get()
        if task is None:
            break
        func, args = task
        try:
            func(*args)
        except Exception as e:
            print(f"[AppendTextToFolderFile] Фоновая ошибка записи метаданных: {e}")
        finally:
            _META_QUEUE.task_done()


def _ensure_worker():
    global _WORKER_STARTED
    with _WORKER_LOCK:
        if not _WORKER_STARTED:
            t = threading.Thread(target=_metadata_worker, daemon=True)
            t.start()
            _WORKER_STARTED = True


def _stop_entire_queue():
    try:
        from server import PromptServer
        PromptServer.instance.prompt_queue.wipe_queue()
    except Exception as e:
        print(f"[AppendTextToFolderFile] Предупреждение при очистке очереди: {e}")
    nodes.interrupt_processing()


class FolderImageIterator:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "folder_path": ("STRING", {"default": r"n:\Фотографии 2026\7 Шоссе Энтузиастов 7"}),
                "index": ("INT", {"default": 0, "min": 0, "max": 100000, "control_after_generate": "increment"}),
            }
        }

    RETURN_TYPES = ("IMAGE", "STRING", "STRING")
    RETURN_NAMES = ("image", "filename", "folder_path")
    FUNCTION = "load_next"
    CATEGORY = "Text/IO"

    def _load_arw(self, full_path):
        if rawpy is None:
            raise ImportError(f"Не удалось импортировать rawpy в {sys.executable}")
        with rawpy.imread(full_path) as raw:
            try:
                thumb = raw.extract_thumb()
                if thumb.format == rawpy.ThumbFormat.JPEG:
                    with Image.open(io.BytesIO(thumb.data)) as img:
                        return ImageOps.exif_transpose(img).convert("RGB")
            except Exception:
                pass
            rgb = raw.postprocess(use_camera_wb=True, half_size=True)
            return Image.fromarray(rgb)

    def load_next(self, folder_path, index):
        clean_dir = os.path.normpath(folder_path.strip())
        if not os.path.isdir(clean_dir):
            raise FileNotFoundError(f"Папка не найдена: {clean_dir}")

        exts = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".arw")
        files = sorted([f for f in os.listdir(clean_dir) if f.lower().endswith(exts)])
        if not files:
            raise ValueError(f"В папке нет поддерживаемых изображений: {clean_dir}")

        total = len(files)

        # Мгновенная остановка ДО вызова нейросети, когда пройдены все файлы
        if index >= total:
            print(f"[FolderImageIterator] Обработаны все {total} файлов. Останавливаю очередь.")
            _stop_entire_queue()
            raise RuntimeError(f"ГОТОВО: Все {total} файлов в папке обработаны!")

        filename = files[index]
        full_path = os.path.join(clean_dir, filename)

        if filename.lower().endswith(".arw"):
            img = self._load_arw(full_path)
        else:
            with Image.open(full_path) as im:
                img = ImageOps.exif_transpose(im).convert("RGB")

        arr = np.array(img).astype(np.float32) / 255.0
        tensor = torch.from_numpy(arr)[None,]

        print(f"[FolderImageIterator] ({index + 1}/{total}) Загружено: {filename}")
        return (tensor, filename, clean_dir)


class AppendTextToFolderFile:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "filename": ("STRING", {"forceInput": True}),
                "keywords": ("STRING", {"forceInput": True}),
                "source_folder": ("STRING", {"forceInput": True}),
                "output_dir": ("STRING", {"default": r"C:\AI_Coder\output"}),
                "write_metadata": ("BOOLEAN", {"default": True}),
                "exiftool_path": ("STRING", {"default": r"C:\AI_Coder\exiftool.exe"}),
            }
        }

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("saved_path",)
    FUNCTION = "append_text"
    OUTPUT_NODE = True
    CATEGORY = "Text/IO"

    def _write_with_exiftool(self, exiftool_path, image_path, tags_list):
        raw_exts = (".arw", ".cr2", ".cr3", ".nef", ".dng", ".orf", ".raf", ".rw2")
        ext = os.path.splitext(image_path)[1].lower()
        is_raw = ext in raw_exts
        target_path = os.path.splitext(image_path)[0] + ".xmp" if is_raw else image_path

        existing_tags = []
        if os.path.exists(target_path):
            read_cmd = [
                exiftool_path,
                "-s3",
                "-charset", "utf8",
                "-sep", ",",
                "-XMP:Subject",
                "-XMP-lr:HierarchicalSubject",
                "-IPTC:Keywords",
                "-EXIF:XPKeywords",
                target_path,
            ]
            read_res = subprocess.run(read_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
            if read_res.returncode == 0 and read_res.stdout.strip():
                for line in read_res.stdout.splitlines():
                    for part in line.replace(";", ",").split(","):
                        clean_t = part.strip()
                        if clean_t and set(clean_t) != {"?"} and clean_t not in existing_tags:
                            existing_tags.append(clean_t)

        merged_tags = list(existing_tags)
        for t in tags_list:
            if t and t not in merged_tags:
                merged_tags.append(t)

        tags_comma = ",".join(merged_tags)
        tags_semi = ";".join(merged_tags)

        args_lines = [
            "-overwrite_original",
            "-charset",
            "utf8",
            "-sep",
            ",",
            f"-XMP:Subject={tags_comma}",
            f"-XMP-lr:HierarchicalSubject={tags_comma}",
        ]

        if not is_raw:
            args_lines.extend([
                "-charset",
                "iptc=utf8",
                "-IPTC:CodedCharacterSet=UTF8",
                f"-IPTC:Keywords={tags_comma}",
                f"-EXIF:XPKeywords={tags_semi}",
            ])

        args_lines.append(target_path)

        fd, arg_file_path = tempfile.mkstemp(suffix=".txt", text=True)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as af:
                af.write("\n".join(args_lines) + "\n")

            res = subprocess.run(
                [exiftool_path, "-@", arg_file_path],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace"
            )
            if res.returncode != 0:
                raise RuntimeError(res.stderr.strip() or res.stdout.strip())
        finally:
            if os.path.exists(arg_file_path):
                os.remove(arg_file_path)

    def _write_fallback_piexif(self, image_path, tags_list):
        if piexif is None:
            return
        ext = os.path.splitext(image_path)[1].lower()
        if ext not in (".jpg", ".jpeg", ".webp", ".tif", ".tiff"):
            return

        try:
            exif_dict = piexif.load(image_path)
        except Exception:
            exif_dict = {"0th": {}, "Exif": {}, "GPS": {}, "1st": {}, "thumbnail": None}

        existing_tags = []
        raw_xp = exif_dict.get("0th", {}).get(piexif.ImageIFD.XPKeywords)
        if raw_xp:
            try:
                decoded = bytes(raw_xp).decode("utf-16le").rstrip("\x00")
                existing_tags = [t.strip() for t in decoded.split(";") if t.strip() and set(t.strip()) != {"?"}]
            except Exception:
                pass

        merged_tags = list(existing_tags)
        for t in tags_list:
            if t not in merged_tags:
                merged_tags.append(t)

        win_keywords = ";".join(merged_tags)
        exif_dict["0th"][piexif.ImageIFD.XPKeywords] = win_keywords.encode("utf-16le") + b"\x00\x00"
        exif_bytes = piexif.dump(exif_dict)
        piexif.insert(exif_bytes, image_path)

    def _write_keywords_task(self, image_path, tags_str, exiftool_path):
        if not os.path.exists(image_path):
            print(f"[AppendTextToFolderFile] Файл не найден: {image_path}")
            return

        tags_list = [t.strip() for t in tags_str.split(",") if t.strip()]
        if not tags_list:
            return

        if exiftool_path and os.path.isfile(exiftool_path):
            self._write_with_exiftool(exiftool_path, image_path, tags_list)
            print(f"[AppendTextToFolderFile] [Фон] XMP/IPTC записаны: {os.path.basename(image_path)}")
        else:
            self._write_fallback_piexif(image_path, tags_list)
            print(f"[AppendTextToFolderFile] [Фон] Windows EXIF записан: {os.path.basename(image_path)}")

    def append_text(self, filename, keywords, source_folder, output_dir, write_metadata=True, exiftool_path=r"C:\AI_Coder\exiftool.exe"):
        clean_folder = os.path.normpath(source_folder.strip())
        folder_name = os.path.basename(clean_folder) or "tags_result"
        os.makedirs(output_dir, exist_ok=True)
        out_path = os.path.join(output_dir, f"{folder_name}.txt")

        fname = filename.strip()

        if os.path.exists(out_path):
            with open(out_path, "r", encoding="utf-8") as f:
                existing_lines = f.readlines()
            if any(line.startswith(f"{fname} — ") for line in existing_lines):
                print(f"[AppendTextToFolderFile] айл {fname} уже есть в списке. ропускаю запись.")
                return (out_path,)

        clean_tags = " ".join(keywords.strip().splitlines())
        line = f"{fname} — {clean_tags}"

        with open(out_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")

        if write_metadata:
            _ensure_worker()
            full_img_path = os.path.join(clean_folder, fname)
            _META_QUEUE.put((self._write_keywords_task, (full_img_path, clean_tags, exiftool_path.strip())))

        return (out_path,)

NODE_CLASS_MAPPINGS = {
    "FolderImageIterator": FolderImageIterator,
    "AppendTextToFolderFile": AppendTextToFolderFile,
}
NODE_DISPLAY_NAME_MAPPINGS = {
    "FolderImageIterator": "Folder Image Iterator (JPG + ARW)",
    "AppendTextToFolderFile": "Append Text To Folder File (Lightroom XMP + TXT)",
}

WEB_DIRECTORY = "./web"
