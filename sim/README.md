# Webots Apartment

On the development Mac, the running simulator and the Robo1 bridge share the Docker network `robo1-webots-dev`. Open macOS Screen Sharing with `open vnc://127.0.0.1:5905`. Enter the eight-character password from the local `.env.webotssim.vnc` file at the repository root. Closing Screen Sharing leaves the station running. Use the Webots play/pause controls to inspect the scene. Pausing also stops simulated camera and motion updates.

After restarting Docker Desktop, run `docker start robo1-webots-gui-sim robo1-webots-gui-bridge`. The web client signs in separately at dev.robo1.app. Its station is **Webots Apartment**.

For another simulator installation, the image starts a shared display when `WEBOTS_VNC_PASSWORD_FILE` names a read-only mounted password file. Publish the display with `-p 127.0.0.1:5905:5900` and give the simulator and bridge the same ROS domain and Docker network. Supply the station key only to the bridge.

The fixed ceiling camera publishes the apartment overview at `/camera/image_raw` on the simulator’s ROS domain (38 on the dev Mac). It sends 640×512 BGRA images stamped with simulation time. Set `LOBBY_FEED_TOPIC=/camera/image_raw` on the ROS bridge to advertise this camera as the station’s `video/feed` capability. Authorized visitors see the feed in the station view. The first viewer starts the shared uplink and the last viewer leaving stops it. The two rover cameras keep their own namespaced topics.

## Calibrating the camera view

Use a fixed camera resolution, horizontal field of view, camera tilt and measured distance to a marker. Repeat each trial three times and record the middle result along with the camera settings. Start in simulation, then repeat under local supervision on the physical rover.

1. Face a marker at a measured range on a flat surface. Drive straight at cruise for one second, leaving room to stop. Record its pixel width before and after the drive. A marker that grows from 40 to 50 pixels has grown by 25%. Compare this fraction across robots at the same starting distance.
2. Start with the marker centered and turn for a measured interval. Record its horizontal pixel displacement as a fraction of the viewport width. For a rectilinear lens, a marker at normalized horizontal position `u` is at angle `atan((2u − 1) × tan(horizontal_FOV / 2))` from center. Divide the change in angle by elapsed time for the measured turn rate.
3. Select cruise gains that produce comparable changes in the image. Record the corresponding meters and radians per second, stopping distance and maximum tested speed. Hold Shift with W/S or the up/down arrows to test the sprint ceiling separately. Repeat after moving the camera, changing the lens, or switching camera crops.

Translation changes apparent size more rapidly near an object. Record the reference distance with the profile so the comparison can be reproduced.
