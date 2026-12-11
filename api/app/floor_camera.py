"""A session-local planar map for a phone held over a textured floor."""
import base64
import binascii
import math
import secrets

import cv2
import numpy as np

from app.navigation import route

WIDTH, HEIGHT = 192, 144
CORNERS = np.float32([[0, 0], [WIDTH, 0], [WIDTH, HEIGHT], [0, HEIGHT]])
CENTER = np.float32([[WIDTH/2, HEIGHT/2], [WIDTH/2, HEIGHT/4]])


def transform(matrix, points):
    return cv2.perspectiveTransform(np.float32(points).reshape(1, -1, 2), matrix)[0]


class FloorCameraMap:
    def __init__(self):
        self.id = secrets.token_hex(12)
        self.detector = cv2.ORB_create(nfeatures=400, edgeThreshold=11, patchSize=21, fastThreshold=10)
        self.matcher = cv2.BFMatcher(cv2.NORM_HAMMING)
        self.frames = []
        self.links = {}
        self.anchor = 0
        self.pose = None
        self.goal = None
        self.outcome = None

    def features(self, encoded):
        if not isinstance(encoded, str) or len(encoded) != WIDTH*HEIGHT*4//3:
            return None
        try:
            image = np.frombuffer(base64.b64decode(encoded, validate=True), np.uint8).reshape(HEIGHT, WIDTH)
        except (ValueError, binascii.Error):
            return None
        keys, desc = self.detector.detectAndCompute(image, None)
        if len(keys) < 20:
            return None
        return np.float32([key.pt for key in keys]), desc

    def locate(self, features):
        points, desc = features
        order = dict.fromkeys([self.anchor, *reversed(range(len(self.frames)))])
        for index in order:
            ref, descriptors, prior, _ = self.frames[index]
            pairs = self.matcher.knnMatch(desc, descriptors, k=2)
            good = [a for a,b in pairs if a.distance < .72*b.distance]
            if len(good) < 15:
                continue
            src = np.float32([points[m.queryIdx] for m in good])
            dst = np.float32([ref[m.trainIdx] for m in good])
            # A similarity model handles translation, yaw and height changes for
            # a downward camera, while rejecting unsupported perspective changes.
            affine, mask = cv2.estimateAffinePartial2D(src, dst, ransacReprojThreshold=2.5)
            if affine is None or mask.sum() < max(14, .65*len(good)):
                continue
            inliers = src[mask.ravel().astype(bool)]
            if cv2.contourArea(cv2.convexHull(inliers)) < .09*WIDTH*HEIGHT:
                continue
            scale = np.linalg.norm(affine[:, 0])
            matrix = prior @ np.vstack([affine, [0, 0, 1]])
            if .72 <= scale <= 1.4 and .3 <= np.linalg.norm(matrix[:2,0]) <= 3:
                return matrix, index
        return None

    def observe(self, encoded):
        self.pose = None
        features = self.features(encoded)
        if features is None:
            return
        match = self.locate(features) if self.frames else (np.eye(3), 0)
        if match is None:
            return
        matrix, index = match
        self.pose = matrix
        center = transform(matrix, CENTER)[0]
        if not self.frames or (len(self.frames)<64 and np.linalg.norm(center-self.frames[index][3]) > WIDTH*.22):
            new = len(self.frames)
            self.links[new] = set()
            if new:
                self.links[new].add(index)
                self.links[index].add(new)
            self.frames.append((*features, matrix, center))
            index = new
        self.anchor = index
        if self.goal and np.linalg.norm(center-self.goal[0]) <= WIDTH*.065:
            self.outcome = "succeeded"

    def pick(self, encoded, u, v):
        if self.pose is None or not all(type(n) in (int, float) and 0<=n<=1 for n in (u,v)):
            return False
        features = self.features(encoded)
        match = self.locate(features) if features else None
        if match is None:
            return False
        matrix, index = match
        point = transform(matrix, [[u*WIDTH,v*HEIGHT]])[0]
        self.goal, self.outcome = (point, index), "open"
        return True

    def pick_map(self, x, y):
        if self.pose is None or not all(type(v) in (int,float) and abs(v)<=1000 for v in (x,y)):
            return False
        point = np.float32([x*WIDTH,-y*WIDTH])
        for index, frame in enumerate(self.frames):
            corners = transform(frame[2], CORNERS)
            if cv2.pointPolygonTest(corners, tuple(map(float,point)), False) >= 0:
                self.goal, self.outcome = (point, index), "open"
                return True
        return False

    def snapshot(self):
        def xy(p):
            return [round(float(p[0])/WIDTH, 4), round(float(-p[1])/WIDTH, 4)]
        pose = transform(self.pose, CENTER) if self.pose is not None else None
        goal = xy(self.goal[0]) if self.goal else None
        cue = None
        if self.goal and self.outcome=="open" and pose is not None:
            target, destination = self.goal
            if destination != self.anchor:
                legs = route(self.anchor,destination,self.links.__getitem__,
                    lambda a,b: math.dist(self.frames[a][3],self.frames[b][3]))
                if legs:
                    target = self.frames[legs[0]][3]
            direction = target-pose[0]
            forward = pose[1]-pose[0]
            bearing = math.atan2(forward[0]*direction[1]-forward[1]*direction[0],np.dot(forward,direction))
            cue = "Turn right" if bearing>.32 else "Turn left" if bearing<-.32 else "Walk forward"
        return {"map_id":self.id,"units":"reference_view_width","footprints":[
                    [xy(p) for p in transform(f[2],CORNERS)] for f in self.frames],
                "position":xy(pose[0]) if pose is not None else None,
                "goal":goal,"outcome":self.outcome,"cue":cue}
