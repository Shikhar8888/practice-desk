FROM python:3.12-slim
# libgl/glib are needed by OpenCV (pulled in by rapidocr)
RUN apt-get update && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 && rm -rf /var/lib/apt/lists/*
RUN useradd -m -u 1000 app
WORKDIR /home/app/code
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=app . .
USER app
# Sized for a 512 MB host: one OCR job at a time, detection on a 1280 px copy (demo seed peaks ~390 MB in this image; 960 px loses words on the timber scan), single-threaded OCR (thread count follows the host's cores, not our CPU share), fewer malloc arenas
ENV DATA_DIR=/home/app/data WORKERS=1 OCR_DET_MAX_PX=1280 OCR_THREADS=1 OMP_NUM_THREADS=1 MALLOC_ARENA_MAX=2 PORT=7860
EXPOSE 7860
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT}"]
