# Browser disconnect timing test

Run from the repository root with Chrome, Node, Docker and the API virtual environment installed. The Docker image contains ROS 2 Humble and pins the WebRTC dependencies used in this test. Docker publishes UDP ports 45740–45747 on host loopback. The fixture uses local-only ROS discovery, a temporary SQLite reservation, synthetic video and a recording motor driver.

```sh
docker build -t robo1-drive-disconnect - < api/tests/drive_disconnect/Dockerfile
(cd web && VITE_API_BASE_URL=/api npm run build)
npm install --prefix /tmp/robo1-drive-browser playwright-core
PYTHONPATH=api NODE_PATH=/tmp/robo1-drive-browser/node_modules api/.venv/bin/python api/tests/drive_disconnect/run.py
```

Chrome holds Forward or Reverse on the guest operator page. The test kills the disposable Chrome process while its data channel is sending. The API and ROS bridge exchange commands over WebRTC. The bridge publishes a real ROS Joy message to the Rosmaster controller. The motor driver records the controller’s actual output calls. The test reports the time from the last browser drive input to the first zero motor command, checks that motion does not resume, and includes measured clock synchronization uncertainty in its 500 ms pass criterion. Results measure this machine and network path.
