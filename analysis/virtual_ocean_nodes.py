"""Place related events without coordinates on ocean polygons for display only."""
import math
from collections import defaultdict

def distance(a, b):
    y, x = map(math.radians, a)
    z, w = map(math.radians, b)
    h = math.sin((z-y)/2)**2 + math.cos(y)*math.cos(z)*math.sin((w-x)/2)**2
    return 12742 * math.asin(math.sqrt(max(0, min(1, h))))

def inside(point, ring):
    y,x=point
    hit=False
    for (a,b),(c,d) in zip(ring,ring[1:]+ring[:1]):
        if (b>y)!=(d>y) and x < a+(c-a)*(y-b)/(d-b):
            hit=not hit
    return hit

def ocean_predicate(geojson):
    polygons=[]
    for f in geojson['features']:
        g=f['geometry']
        if g['type']=='Polygon':
            polygons.append(g['coordinates'])
        elif g['type']=='MultiPolygon':
            polygons.extend(g['coordinates'])
        else:
            raise ValueError('Expected polygon')
    return lambda p: any(inside(p,r[0]) and not any(inside(p,h) for h in r[1:]) for r in polygons)

def place_nodes(real, edges, ocean, spacing_km=75):
    """real maps IDs to (latitude, longitude). Return virtual coordinates and unplaced IDs.
    Deterministic grid search with local refinement. Components without anchors stay unplaced.
    """
    if spacing_km<0:
        raise ValueError('Negative spacing')
    graph=defaultdict(set)
    for a,b in edges:
        if a!=b:
            graph[a].add(b)
            graph[b].add(a)
    pos=dict(real)
    virtual={}
    pending=set(graph)-pos.keys()
    if not pending:
        return virtual,[]
    grid=[(y,x) for y in range(-88,89,2) for x in range(-180,180,2) if ocean((y,x))]
    def choose(neighbors, occupied, current=None):
        def valid(p):
            return all(distance(p,q)>=spacing_km for q in occupied)
        def score(p):
            return sum(distance(p,q) for q in neighbors)/len(neighbors)
        candidates=[p for p in grid if valid(p)]
        if current is not None and valid(current):
            candidates.append(current)
        if not candidates:
            return None
        best=min(candidates,key=lambda p:(score(p),p))
        for step in (0.5,0.1):
            y,x=best
            local=[(round(y+i*step,6),round((x+j*step+180)%360-180,6))
                   for i in range(-4,5) for j in range(-4,5)]
            best=min([best]+[p for p in local if abs(p[0])<90 and ocean(p) and valid(p)],
                     key=lambda p:(score(p),p))
        return best
    while pending:
        ready=sorted((i for i in pending if graph[i]&pos.keys()),
                     key=lambda i:(-len(graph[i]&pos.keys()),i))
        if not ready:
            break
        i=ready[0]
        pending.remove(i)
        p=choose([pos[j] for j in sorted(graph[i]&pos.keys())],list(pos.values()))
        if p is not None:
            pos[i]=virtual[i]=p
    for _ in range(2):
        for i in sorted(virtual):
            p=choose([pos[j] for j in sorted(graph[i]&pos.keys())],
                     [v for j,v in pos.items() if j!=i],pos[i])
            if p is not None:
                pos[i]=virtual[i]=p
    return virtual,sorted(set(graph)-pos.keys())
