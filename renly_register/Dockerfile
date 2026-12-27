ARG BUILD_FROM
FROM python:3.11-slim

# ffmpeg + libgl are what OpenCV needs to decode the RTSP H.264/H.265 stream.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg libgl1 \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir opencv-python-headless numpy requests

COPY detector.py /detector.py
COPY calibrate.py /calibrate.py
COPY run.sh /run.sh
RUN chmod +x /run.sh

CMD [ "/run.sh" ]
