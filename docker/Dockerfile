FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY static ./static
COPY main.py .

# 语音模型不打包进镜像，运行时挂载到 /app/models/voice（代码默认路径）
ENV HOME=/data
ENV PYTHONUNBUFFERED=1
EXPOSE 4466
CMD ["python", "main.py"]
