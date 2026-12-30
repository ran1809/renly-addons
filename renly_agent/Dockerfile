FROM mcr.microsoft.com/playwright/python:v1.49.1-jammy

ENV PYTHONUNBUFFERED=1 TZ=Asia/Jerusalem
RUN apt-get update && apt-get install -y --no-install-recommends poppler-utils libzbar0 ffmpeg && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir playwright==1.49.1 requests==2.32.3 tzdata pyzbar==0.1.9 pillow google-auth==2.37.0 openpyxl==3.1.5 \
 && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone

COPY run.py /run.py
CMD ["python3", "/run.py"]
