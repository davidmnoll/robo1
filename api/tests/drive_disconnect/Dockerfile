FROM ros:humble-ros-base

RUN apt-get update && apt-get install -y --no-install-recommends python3-pip \
    && rm -rf /var/lib/apt/lists/*
RUN python3 -m pip install --no-cache-dir --only-binary=:all: 'aiortc==1.15.0' 'cryptography>=45,<46' 'pyopenssl>=25,<25.3' requests websocket-client
