import logging
import multiprocessing as mp
import os
import queue
import threading
import traceback

from app.core.config import DIR_MODELS, TMP_DIR
from app.core.mappings import MODEL_MAPPING
from app.services.split_base_service import SplitBaseService

logger = logging.getLogger(__name__)

_GLOBAL_MODEL_LOCK = threading.Lock()

def _run_separation_worker(
    model_filename: str,
    abs_path: str,
    base_name: str,
    output_dir: str,
    tracks_to_keep: list[str],
    result_queue: mp.Queue,
) -> None:
    try:
        from audio_separator.separator import Separator

        separator = Separator(
            output_dir=output_dir,
            model_file_dir=DIR_MODELS,
        )
        separator.load_model(model_filename=model_filename)
        output_files = separator.separate(abs_path)

        final_files = []
        for file in output_files:
            original_path = file if os.path.isabs(file) else os.path.join(output_dir, file)
            if not os.path.exists(original_path):
                original_path = os.path.join(TMP_DIR, file)

            kept = False
            for track in tracks_to_keep:
                if f"_({track})_" in os.path.basename(file).lower():
                    _, ext = os.path.splitext(file)
                    final_track_name = MODEL_MAPPING.get(track, track)
                    new_name = f"{base_name}_{final_track_name}{ext}"
                    new_path = os.path.join(output_dir, new_name)

                    os.rename(original_path, new_path)
                    final_files.append(new_path)
                    kept = True
                    break

            if not kept and os.path.exists(original_path):
                os.remove(original_path)

        result_queue.put(("ok", final_files))
    except Exception:
        result_queue.put(("error", traceback.format_exc()))


class SplitLocalService(SplitBaseService):

    def __init__(self, service_name: str, model_filename: str, enum_class):
        super().__init__(service_name, enum_class)
        self.model_filename = model_filename
        logger.info(f"*** {service_name} configured for on-demand execution ({model_filename})")

    def _perform_separation(
        self, abs_path: str, base_name: str, output_dir: str, tracks_to_keep: list
    ) -> list[str]:
        with _GLOBAL_MODEL_LOCK:
            logger.info(f"*** Spawning isolated worker for model {self.model_filename}...")

            ctx = mp.get_context("spawn")
            result_queue = ctx.Queue()
            process = ctx.Process(
                target=_run_separation_worker,
                args=(
                    self.model_filename,
                    abs_path,
                    base_name,
                    output_dir,
                    tracks_to_keep,
                    result_queue,
                ),
            )

            process.start()

            result = None
            try:
                while True:
                    try:
                        result = result_queue.get(timeout=1.0)
                        break
                    except queue.Empty:
                        if not process.is_alive():
                            try:
                                result = result_queue.get_nowait()
                            except queue.Empty:
                                result = None
                            break
            finally:
                process.join()
                result_queue.close()

            if result is None:
                raise RuntimeError(
                    f"Worker process for {self.model_filename} terminated unexpectedly "
                    f"(exit code {process.exitcode})"
                )

            status, payload = result

            if status == "error":
                logger.error(f"*** Worker failed for {self.model_filename}:\n{payload}")
                raise RuntimeError(f"Separation failed for {self.model_filename}")

            if process.exitcode != 0:
                raise RuntimeError(
                    f"Worker process for {self.model_filename} crashed with exit code {process.exitcode}"
                )

            logger.info(f"*** Model {self.model_filename} finished and memory released.")
            return payload