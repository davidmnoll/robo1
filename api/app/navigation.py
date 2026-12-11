"""Plan in a station map frame; turn each reachable local waypoint into a Joy sample."""
from heapq import heappop, heappush
import math


def route(start, goal, neighbors, distance):
    """A* with Euclidean edge costs and heuristic. Return legs after the start."""
    frontier = [(distance(start, goal), 0., start)]
    previous, costs = {start: None}, {start: 0.}
    while frontier:
        _, spent, node = heappop(frontier)
        if spent != costs[node]:
            continue
        if node == goal:
            legs = []
            while previous[node] is not None:
                legs.append(node)
                node = previous[node]
            return legs[::-1]
        for other in neighbors(node):
            cost = spent + distance(node, other)
            if cost < costs.get(other, math.inf):
                costs[other], previous[other] = cost, node
                heappush(frontier, (cost + distance(other, goal), cost, other))
    return None


def follow_waypoint(position, yaw, point, tolerance=.1):
    dx, dy = point[0] - position[0], point[1] - position[1]
    distance = math.hypot(dx, dy)
    axes = [0.] * 6
    if distance <= tolerance:
        return axes, True
    error = math.remainder(math.atan2(dy, dx) - yaw, math.tau)
    if abs(error) <= .10:
        axes[1] = min(.35, distance)
    else:
        axes[3] = math.copysign(min(.6, max(.12, abs(error))), error)
    return axes, False


def obstacle_route(start, goal, walls, radius):
    """Visibility graph around footprint-inflated oriented rectangles."""
    def clear(a, b):
        for wall in walls:
            ax, ay = wall.to_local(*a)
            bx, by = wall.to_local(*b)
            low, high = 0., 1.
            for x, delta, limit in ((ax,bx-ax,wall.hw+radius), (ay,by-ay,wall.hh+radius)):
                if abs(delta) < 1e-10:
                    if abs(x) > limit:
                        break
                else:
                    enter, leave = sorted(((-limit-x)/delta, (limit-x)/delta))
                    low, high = max(low, enter), min(high, leave)
                    if low > high:
                        break
            else:
                return False
        return True

    if clear(start, goal):
        return [goal]
    # Bound visibility-graph work on a shared API worker. Fail closed in dense maps.
    if len(walls) > 32:
        return None
    vertices = {goal}
    for wall in walls:
        for sign_x in (-1,1):
            for sign_y in (-1,1):
                x, y = sign_x*(wall.hw+radius+.15), sign_y*(wall.hh+radius+.15)
                vertices.add((wall.cx+x*wall._cos-y*wall._sin, wall.cy+x*wall._sin+y*wall._cos))
    return route(start, goal, lambda a:(b for b in vertices if b != a and clear(a,b)), math.dist)
