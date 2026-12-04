"""Bounded common vertical HUD translation. No OCR, no threshold relaxation."""
import cv2
import numpy as np

LIMIT = 60
NUMBER_MIN = .85


def shift_slots(slots, dy):
    return [{k:[x,y+dy,w,h] for k,(x,y,w,h) in row.items()} for row in slots]


def offset_scores(gray, rect, template, limit=LIMIT):
    x,y,w,h=rect
    th,tw=template.shape
    out=np.full(2*limit+1,-1.,dtype=np.float32)
    left=max(0,x-3); right=min(gray.shape[1],x+tw+3)
    top=max(0,y-limit); bottom=min(gray.shape[0],y+limit+th)
    strip=gray[top:bottom,left:right]
    if strip.shape[0]<th or strip.shape[1]<tw: return out
    scores=cv2.matchTemplate(strip,template,cv2.TM_CCOEFF_NORMED)
    # Vectorize row maxima; keep the exact original threshold and variance gate.
    best_x=np.argmax(scores,axis=1)
    best_score=scores[np.arange(scores.shape[0]),best_x]
    dy=np.arange(scores.shape[0])+top-y
    eligible=np.flatnonzero((dy>=-limit)&(dy<=limit)&np.isfinite(best_score)&(best_score>=NUMBER_MIN))
    for j in eligible:
        k=int(best_x[j]);value=float(best_score[j])
        if strip[j:j+th,k:k+tw].std()>=10:out[dy[j]+limit]=value
    return out


def recover_translucent_four(image, layout, scores, nearby, templates, strict_layout, active_check):
    """Use three exact digit anchors when only the translucent active digit is weak."""
    supported = nearby >= NUMBER_MIN
    positions = np.flatnonzero(np.count_nonzero(supported, axis=0) == 3)
    if (not len(positions) or positions[-1]-positions[0] > 12
            or np.any(np.diff(positions) != 1)):
        return None
    strong = supported[:,positions[0]]
    if not np.all(supported[:,positions] == strong[:,None]):
        return None
    missing = int(np.flatnonzero(~strong)[0])
    best = max(positions, key=lambda i: (scores[strong,i].min(),
                                        nearby[strong,i].min(), -abs(i-LIMIT)))
    dy = int(best)-LIMIT
    rows = shift_slots(layout['slots'],dy)
    _, diagnostics = strict_layout(image,{**layout,'slots':rows},templates)
    if any(score < NUMBER_MIN for i,score in enumerate(diagnostics['4']) if strong[i]):
        return None
    if not active_check(image,rows,missing+1):
        return None
    return (rows,diagnostics,dy),missing+1


def find_alignment(image, layout, templates, slots_for_count, strict_layout, active_check, cache=None, mode=None):
    """Find a unique count and a compact peak at a common offset; strictly recheck.

    One-pixel per-row rounding tolerance is permitted, never a score relaxation.
    A translated candidate must have an unambiguous arrow and no number conflict.
    """
    gray=cv2.cvtColor(image,cv2.COLOR_BGR2GRAY)
    def scores_for(rect, template, limit=LIMIT):
        if cache is None: return offset_scores(gray,rect,template,limit)
        x,y,_,_=rect; th,tw=template.shape
        pixels=gray[max(0,y-limit):min(gray.shape[0],y+limit+th),max(0,x-3):min(gray.shape[1],x+tw+3)]
        key=(mode,gray.shape,tuple(rect),limit,template.shape,template.tobytes())
        hit,values=cache.lookup('alignment',key,pixels)
        if not hit:
            values=offset_scores(gray,rect,template,limit)
            cache.store('alignment',key,pixels,values)
        return values
    options=[]; summary={}
    for n in (1,2,3,4):
        slots=slots_for_count(layout,n)
        a=np.stack([scores_for(r['number'],templates[i]) for i,r in enumerate(slots)])
        # One pixel tolerance for odd row spacing / resize rounding.
        pad=np.pad(a,((0,0),(1,1)),constant_values=-1.)
        near=np.maximum.reduce([pad[:,:-2],pad[:,1:-1],pad[:,2:]])
        good=np.flatnonzero(np.min(near,axis=0)>=NUMBER_MIN)
        summary[str(n)]={'common_offsets':[int(i-LIMIT) for i in good], 'best_per_digit':[float(v) for v in a.max(axis=1)]}
        if len(good):
            groups=np.split(good,np.flatnonzero(np.diff(good)>1)+1)
            rank=lambda i:(float(a[:,i].min()),float(near[:,i].min()),float(near[:,i].mean()),-abs(int(i)-LIMIT))
            for group in groups:
                idx=int(max(group,key=rank)); dy=idx-LIMIT
                # Prefixes of longer parties may also align inside +/-60.
                if n<4:
                    nextrow=shift_slots([layout['slots'][n]],slots[0]['number'][1]-layout['slots'][0]['number'][1]+dy)[0]
                    if np.max(scores_for(nextrow['number'],templates[n],limit=5))>=NUMBER_MIN:
                        summary[str(n)]['rejected']='extra_digit'
                        continue
                if int(group[-1]-group[0])>12:
                    return None,{'status':'ambiguous_offset','candidates':summary}
                options.append((n,dy))
    # The last score matrix describes the four-person layout. Try it only if
    # normal matching found no candidate or a three-row prefix it would reject.
    partial = False
    if len(options)==1:
        n,dy=options[0]
        first_y=slots_for_count(layout,n)[0]['number'][1]+dy
        partial=any(abs(first_y-slots_for_count(layout,m)[0]['number'][1])<=LIMIT+1 for m in range(n+1,5))
    if not options or (partial and n==3):
        recovered=recover_translucent_four(image,layout,a,near,templates,strict_layout,active_check)
        if recovered is not None:
            result,slot=recovered
            return result,{'status':'aligned_translucent','recovered_slot':slot,'candidates':summary}
    if len(options)!=1:
        return None,{'status':('ambiguous_offset' if len({n for n,_ in options})==1 else 'ambiguous_count') if options else 'no_common_offset','candidates':summary}
    # A shorter party shifted upward can be geometrically indistinguishable
    # from the prefix of a longer party shifted downward with an occluded last
    # number. Without positive evidence of the count, refuse this overlap.
    if partial:
        return None,{'status':'ambiguous_partial_count','candidate_offset_y':dy,'candidates':summary}
    moved={**layout,'slots':shift_slots(layout['slots'],dy)}
    slots,diag=strict_layout(image,moved,templates)
    if slots is None or len(slots)!=n:
        return None,{'status':'strict_recheck_failed','failed_check':'number_layout','candidate_offset_y':dy,'candidate_count':n,'strict_scores':diag,'candidates':summary}
    if not active_check(image,slots):
        return None,{'status':'strict_recheck_failed','failed_check':'active_indicator','candidate_offset_y':dy,'candidate_count':n,'strict_scores':diag,'candidates':summary}
    # A shorter translated layout must not hide an additional sequential digit.
    # Check the next row in the same coordinate system even outside the 4-row base.
    if n<4:
        nextrow=shift_slots([layout['slots'][n]],slots[0]['number'][1]-layout['slots'][0]['number'][1])[0]
        if np.max(scores_for(nextrow['number'],templates[n],limit=5))>=NUMBER_MIN:
            return None,{'status':'extra_digit','candidate_offset_y':dy,'candidates':summary}
    return (slots,diag,dy),{'status':'aligned','candidates':summary}
