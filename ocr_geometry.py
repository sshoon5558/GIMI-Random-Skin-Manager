"""Experimental right-anchored, uniform-scale HUD recovery. Fail closed."""
import json
import cv2
import numpy as np
from ocr_release_policy import check_deadline

SCALES=tuple(round(.8+i*.025,3) for i in range(17))

def height_canvas(image,size):
    """Preserve aspect ratio, align the right edge; never stretch horizontally."""
    bw,bh=map(int,size); h,w=image.shape[:2]
    if min(w,h)<2 or not .42<=w/h<=1.3:
        raise RuntimeError('지원되지 않는 캡처 화면비')
    nw=round(w*bh/h)
    im=cv2.resize(image,(nw,bh),interpolation=cv2.INTER_AREA if h>=bh else cv2.INTER_CUBIC) if (nw,bh)!=(w,h) else image
    if nw>=bw: return im[:,nw-bw:]
    out=np.zeros((bh,bw,3),np.uint8);out[:,bw-nw:]=im
    return out

def width_canvas(image,size):
    """Preserve aspect ratio, anchor right and bottom for width-scaled HUD."""
    bw,bh=map(int,size); h,w=image.shape[:2]
    if min(w,h)<2 or not .42<=w/h<=1.3:
        raise RuntimeError('지원되지 않는 캡처 화면비')
    nh=round(h*bw/w)
    im=cv2.resize(image,(bw,nh),interpolation=cv2.INTER_AREA if w>=bw else cv2.INTER_CUBIC) if (bw,nh)!=(w,h) else image
    if nh>=bh: return im[nh-bh:,:]
    out=np.zeros((bh,bw,3),np.uint8);out[bh-nh:,:]=im
    return out


def canvas_mapping(image,size,mode):
    """Raw -> canvas transform, including crop/pad translation and rounding."""
    bw,bh=map(int,size); h,w=image.shape[:2]
    if mode=='width': nw,nh=bw,round(h*bw/w)
    else: nw,nh=round(w*bh/h),bh
    return nw/w,nh/h,bw-nw,bh-nh


def source_bounds(image,size,mode):
    _,_,dx,dy=canvas_mapping(image,size,mode)
    return max(0,dx),max(0,dy)


def roi_bounds(rows):
    bounds=[(x,y,x+w,y+h) for r in rows for x,y,w,h in r.values()]
    bounds.extend((r['number'][0]-220,r['number'][1]-100,r['number'][0]+50,r['number'][1]+100) for r in rows)
    return bounds


def covered(rows,size,left=0,top=0,scale=1.,tx=0.,ty=0.):
    bw,bh=size
    return all(scale*a+tx>=left+1 and scale*b+ty>=top+1 and scale*c+tx<=bw-1 and scale*d+ty<=bh-1 for a,b,c,d in roi_bounds(rows))


def canonical(image,size,geometry):
    im=(width_canvas if geometry.get('base_mode')=='width' else height_canvas)(image,size)
    s,tx,ty=geometry['scale'],geometry['tx'],geometry['ty']
    return cv2.warpAffine(im,np.float32([[s,0,tx],[0,s,ty]]),tuple(size),flags=cv2.INTER_LINEAR|cv2.WARP_INVERSE_MAP)


def same_physical_hud(raw,size,a,b):
    """Do not equate distinct physical layouts just because counts agree."""
    if len(a[1])!=len(b[1]) or a[6]!=b[6]: return False
    def points(hud):
        g=hud[7]['geometry']; mode=g.get('base_mode',g['mode'])
        sx,sy,dx,dy=canvas_mapping(raw,size,mode)
        s=g['scale']; tx=g.get('tx',0.);ty=g.get('ty',0.)
        # Map both number corners back to raw pixels; tolerate rounding only.
        return np.array([((s*x+tx-dx)/sx,(s*y+ty-dy)/sy) for row in hud[1]
                         for x,y in ((row['number'][0],row['number'][1]),(row['number'][0]+row['number'][2],row['number'][1]+row['number'][3]))])
    return bool(np.max(np.abs(points(a)-points(b)))<=max(2.,raw.shape[1]/size[0]*5.))

def _scale_proposals(gray,layout,templates,slots_for_count,deadline=None):
    bw,bh=layout['size']; left=max(0,bw-360); top=260; bottom=min(bh,1350)
    strip=gray[top:bottom,left:bw]; base=layout['slots']; proposals=[]
    for s in SCALES:
        check_deadline(deadline)
        ts=[cv2.resize(t,(max(1,round(t.shape[1]*s)),max(1,round(t.shape[0]*s))),interpolation=cv2.INTER_AREA if s<1 else cv2.INTER_LINEAR) for t in templates]
        t=ts[0]; heat=cv2.matchTemplate(strip,t,cv2.TM_CCOEFF_NORMED)
        for _ in range(4):
            _,v,_,(x,y)=cv2.minMaxLoc(heat)
            if v<.85: break
            heat[max(0,y-20):y+21,max(0,x-20):x+21]=-1
            x+=left;y+=top
            for n in (1,2,3,4):
                rows=slots_for_count(layout,n); bx,by,_,_=rows[0]['number']
                # The HUD center can translate, but not arbitrarily far. Keep
                # the original centered party model and bound the displacement.
                tx=x-s*bx;ty=y-s*by
                cx=bw+(bx-bw)*s; cy=bh/2+(by-bh/2)*s
                if abs(x-cx)>110 or abs(y-cy)>75: continue
                vals=[float(v)]; points=[(x,y)]; valid=True
                for i,r in enumerate(rows[1:],1):
                    px,py,_,_=r['number']; px=round(s*px+tx);py=round(s*py+ty);tt=ts[i];th,tw=tt.shape
                    a=gray[max(0,py-5):py+th+5,max(0,px-4):px+tw+4]
                    if a.shape[0]<th or a.shape[1]<tw: valid=False;break
                    _,score,_,loc=cv2.minMaxLoc(cv2.matchTemplate(a,tt,cv2.TM_CCOEFF_NORMED))
                    score=float(score)
                    if score<.85: valid=False;break
                    vals.append(score)
                    points.append((max(0,px-4)+loc[0],max(0,py-5)+loc[1]))
                if not valid: continue
                # Do not interpret a partial longer party as a shorter one.
                if n<4:
                    next_y=y+s*(base[n]['number'][1]-base[0]['number'][1]);tt=ts[n];th,tw=tt.shape;py=round(next_y)
                    a=gray[max(0,py-6):py+th+6,max(0,x-5):x+tw+5]
                    if a.shape[0]>=th and a.shape[1]>=tw and float(cv2.matchTemplate(a,tt,cv2.TM_CCOEFF_NORMED).max())>=.85: continue
                    if any(abs(y-(bh/2+(slots_for_count(layout,m)[0]['number'][1]-bh/2)*s))<=76 for m in range(n+1,5)): continue
                proposals.append((min(vals),sum(vals)/len(vals),n,s,tx,ty,x,y,points))
    return proposals


def find_geometry(image,layout,templates,slots_for_count,strict,active_check,valid_left=0,valid_top=0,base_mode='height',cache=None,deadline=None):
    """Search numbered glyphs in a bounded strip; require a common scale and transform.
    All proposed candidates are rechecked at original thresholds on canonical pixels.
    A smaller party with a plausible longer prefix is refused, not guessed.
    """
    check_deadline(deadline)
    gray=cv2.cvtColor(image,cv2.COLOR_BGR2GRAY)
    bw,bh=layout['size']
    # Proposal stage reads only grayscale number-search pixels. With a shared
    # digit X coordinate all follow-up patches remain to the right of strip-6.
    # Custom non-column layouts conservatively use the entire canvas.
    xs={r['number'][0] for r in layout['slots']}
    evidence=gray[:,max(0,bw-366):] if len(xs)==1 else gray
    key=(base_mode,gray.shape,json.dumps(layout,sort_keys=True),tuple((t.shape,t.tobytes()) for t in templates)) if cache is not None else None
    hit,proposals=cache.lookup('scale',key,evidence) if cache is not None else (False,None)
    if not hit:
        proposals=_scale_proposals(gray,layout,templates,slots_for_count,deadline)
        if cache is not None: cache.store('scale',key,evidence,proposals)
    # Even on a hit, ambiguity, coverage, warp, strict number and arrow checks
    # below are evaluated on the CURRENT frame, never cached.
    if not proposals:return None,{'status':'no_scale_candidate'}
    proposals.sort(reverse=True)
    # Nearby scale hypotheses describe the same physical HUD. Distinct counts
    # or separated locations are ambiguous even if one has a higher score.
    best=proposals[0]; _,_,n,s,tx,ty,x,y,_=best
    if any(p[2]!=n or abs(p[6]-x)>10 or abs(p[7]-y)>10 or abs(p[3]-s)>.10 for p in proposals):
        return None,{'status':'ambiguous_scale_geometry','proposals':len(proposals)}
    for _,_,n,s,tx,ty,x,y,points in proposals[:8]:
        check_deadline(deadline)
        rows=slots_for_count(layout,n)
        choices=[(s,tx,ty)]
        spacing=None
        if n>=2:
            ys=np.array([r['number'][1] for r in rows],float); actual=np.array([p[1] for p in points],float)
            spacing=float((actual[-1]-actual[0])/(n-1))
            fitted=float(np.dot(ys-ys.mean(),actual-actual.mean())/np.sum((ys-ys.mean())**2))
            fy=float(np.mean(actual-fitted*ys));fx=float(np.mean([p[0]-fitted*r['number'][0] for p,r in zip(points,rows)]))
            if .79<=fitted<=1.21 and abs(fitted-s)<=.025 and np.max(abs(actual-(fitted*ys+fy)))<=2:
                choices.insert(0,(fitted,fx,fy))
        for scale,dx,dy in choices:
            # Every name/arrow/number and portrait search ROI must be inside real pixels.
            if not covered(rows,(bw,bh),valid_left,valid_top,scale,dx,dy): continue
            g={'mode':'scale','base_mode':base_mode,'scale':scale,'tx':float(dx),'ty':float(dy),'anchor_x':x,'anchor_y':y,'slot_spacing':spacing}
            im=cv2.warpAffine(image,np.float32([[scale,0,dx],[0,scale,dy]]),(bw,bh),flags=cv2.INTER_LINEAR|cv2.WARP_INVERSE_MAP)
            checked,diag=strict(im,layout,templates)
            if checked is not None and len(checked)==n and active_check(im,checked):
                return (im,checked,diag,g),{'status':'aligned_scale','proposals':len(proposals)}
    return None,{'status':'strict_scale_recheck_failed','proposals':len(proposals)}

# Narrow verification ROI, relative to the original broad region. It includes
# all 1–4 count layouts, number search, DDS and name/arrow margins at scale 1.
COMPACT=(.54,.137,1.,.596)


def expand_capture(image,meta,broad):
    """Reconstruct original raw coordinate canvas; do not invent valid pixels."""
    w,h=meta['client_size']; l,t,r,b=broad
    x,y=round(w*l),round(h*t); W,H=round(w*r)-x,round(h*b)-y
    a,d=meta['roi_origin_client']; a-=x;d-=y
    ih,iw=image.shape[:2]
    if a<0 or d<0 or a+iw>W or d+ih>H: raise RuntimeError('축소 캡처 좌표 불일치')
    out=np.zeros((H,W,3),np.uint8);out[d:d+ih,a:a+iw]=image
    normalized={**meta,'roi':list(broad),'roi_origin_client':[x,y],'roi_size':[W,H]}
    return out,normalized
