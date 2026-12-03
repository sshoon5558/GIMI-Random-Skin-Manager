"""Optional DDS candidates; identity authorization is separate in ocr_hybrid."""
import json
import time
from pathlib import Path
import cv2
import numpy as np

# Sizes are nominal full texture widths at the calibrated 1274x2048 HUD.
# The two asset families have different transparent margins.
SIZES = {128: tuple(range(168,217,8)), 256: tuple(range(132,165,4))}
COARSE_LIMIT = 5
SCORE_MIN = .88
MARGIN_MIN = .10
GRAY_MIN = .93
GRAY_MARGIN = .20
HYBRID_COLOR_MIN = .92


def _key(s):
    return ''.join(c for c in str(s).casefold() if c.isalnum())


def _template(rgba, size, factor, gray):
    n = round(size*factor)
    b = cv2.resize(rgba, (n,n), interpolation=cv2.INTER_AREA if n < rgba.shape[0] else cv2.INTER_LINEAR)
    mask = cv2.erode((b[:,:,3]>=250).astype(np.uint8),np.ones((3,3),np.uint8))
    x,y,w,h = cv2.boundingRect(mask)
    if w<5 or h<5 or np.count_nonzero(mask)<25:
        return None
    rgb=b[:,:,:3][:,:,::-1].copy()
    # High resolution assets can be sharper than the rendered HUD.
    if rgba.shape[0]==256:
        rgb=cv2.GaussianBlur(rgb,(3,3),.8 if factor==.5 else .6)
    if gray: rgb=cv2.cvtColor(rgb,cv2.COLOR_BGR2GRAY)
    t=rgb[y:y+h,x:x+w].copy(); m=mask[y:y+h,x:x+w].copy()
    if float(np.std(t[m>0]))<8: return None
    # Precompute masked, zero-mean template for fast normalized correlation.
    t=t.astype(np.float32); m=m.astype(np.float32); n=float(m.sum())
    centered=(t-t[m>0].mean(axis=0))*(m if gray else m[:,:,None])
    energy=float(np.sum(centered*centered))
    if energy<=1e-6: return None
    return centered,m,n,energy


def _match(roi, template):
    t,m,n,energy=template
    if t.shape[0]>roi.shape[0] or t.shape[1]>roi.shape[1]: return -1.,None
    # Binary-mask CCOEFF_NORMED, equivalent to masked OpenCV formula.
    roi=roi.astype(np.float32,copy=False)
    numerator=cv2.matchTemplate(roi,t,cv2.TM_CCORR)
    channels=cv2.split(roi) if roi.ndim==3 else (roi,)
    variance=np.zeros_like(numerator)
    for c in channels:
        sums=cv2.matchTemplate(c,m,cv2.TM_CCORR)
        squares=cv2.matchTemplate(c*c,m,cv2.TM_CCORR)
        variance+=squares-sums*sums/n
    valid=variance>n*16.0
    r=np.full_like(numerator,-1.)
    r[valid]=numerator[valid]/np.sqrt(variance[valid]*energy)
    r[~np.isfinite(r)]=-1.
    _,score,_,loc=cv2.minMaxLoc(r)
    return float(np.clip(score,-1,1)),loc


class PortraitDB:
    def __init__(self, root, ids, *, selected_paths=None):
        start=time.perf_counter(); self.entries={}; self.errors=[]; self.duplicates=[]
        self.root=Path(root); known={_key(i):i for i in ids}
        aliases={'mizuki':'Yumemizuki Mizuki'}
        aliasfile=self.root/'aliases.json'
        if aliasfile.is_file():
            try:
                extra=json.loads(aliasfile.read_text(encoding='utf-8-sig'))
                if not isinstance(extra,dict): raise ValueError('expected JSON object')
                aliases.update({_key(k):v for k,v in extra.items() if isinstance(v,str)})
            except Exception as e: self.errors.append({'file':str(aliasfile),'error':str(e)})
        if selected_paths is None:
            paths=sorted(p for p in self.root.rglob('*') if p.is_file() and p.suffix.lower()=='.dds') if self.root.is_dir() else []
            candidates=((known.get(_key(aliases.get(_key(path.stem),path.stem))),path) for path in paths)
        else:
            candidates=selected_paths.items()
        for cid,path in candidates:
            if cid is None:
                self.errors.append({'file':str(path),'error':'unknown character ID'}); continue
            try:
                from PIL import Image
                with Image.open(path) as image:
                    if image.format != "DDS": raise ValueError("not a DDS image")
                    if image.size not in [(128,128),(256,256)]: raise ValueError('unsupported DDS size')
                    rgba=np.asarray(image.convert('RGBA'))[::-1].copy()
                resolution=rgba.shape[0]
                coarse=[]; fine=[]; gray_fine=[]
                for size in SIZES[resolution]:
                    f=_template(rgba,size,.5,False); c=_template(rgba,size,.25,True)
                    g=_template(rgba,size,.5,True)
                    if f is not None and c is not None and g is not None:
                        coarse.append((size,c)); fine.append((size,f)); gray_fine.append((size,g))
                if not fine: raise ValueError('no usable opaque template')
                entry={'id':cid,'resolution':resolution,'file':str(path),'coarse':coarse,'fine':fine,'gray_fine':gray_fine}
                old=self.entries.get(cid)
                if old is not None:
                    self.duplicates.append({'id':cid,'file':str(path)})
                    if old['resolution']<=resolution: continue
                self.entries[cid]=entry
            except Exception as e: self.errors.append({'file':str(path),'error':str(e)})
        self.seconds=time.perf_counter()-start

    def summary(self):
        return {'loaded':len(self.entries),'seconds':self.seconds,'assets':{k:{'resolution':v['resolution'],'file':v['file']} for k,v in self.entries.items()},'errors':self.errors,'duplicates':self.duplicates}

    def search(self,image,slot,active=None):
        """Use state-prioritized 128 scales; expand to all scales on uncertain color.
        Gray is a separate, stricter fallback; no claim of death detection.
        """
        start=time.perf_counter()
        x,y,_,_=slot['number']; roi=image[y-100:y+100,x-220:x-4] if y>=100 and x>=220 else None
        out={'candidate':None,'top':[],'margin':None,'seconds':0.,'coarse_count':0,'fine_count':0,
             'gray_fine_count':0,'gray_top':[],'gray_margin':None,'mode':None,'expanded':False,'reason':None}
        if roi is None or roi.shape!=(200,216,3) or not self.entries:
            out['reason']='no usable ROI or DDS'; out['seconds']=time.perf_counter()-start; return out
        fine=cv2.resize(roi,(108,100),interpolation=cv2.INTER_AREA)
        gray=cv2.cvtColor(fine,cv2.COLOR_BGR2GRAY)
        coarse=cv2.cvtColor(cv2.resize(roi,(54,50),interpolation=cv2.INTER_AREA),cv2.COLOR_BGR2GRAY)
        cache={}
        def rank(restricted):
            ranking=[]
            for cid,entry in self.entries.items():
                matches=[]
                for size,t in entry['coarse']:
                    if restricted and entry['resolution']==128 and size not in ((168,176,184) if active else (192,200,208)):
                        continue
                    key=(cid,size)
                    if key not in cache:
                        cache[key]=_match(coarse,t); out['coarse_count']+=1
                    score,loc=cache[key]; matches.append((score,size,loc))
                if matches:
                    matches.sort(key=lambda v:-v[0]); ranking.append((matches[0][0],cid,matches))
            return sorted(ranking,key=lambda v:(-v[0],v[1]))
        def refine(ranking,is_gray):
            result=[]; view=gray if is_gray else fine
            field='gray_fine_count' if is_gray else 'fine_count'
            for cs,cid,matches in ranking[:COARSE_LIMIT]:
                entry=self.entries[cid]; best=(-2.,None,None)
                fine_by_size=dict(entry['gray_fine' if is_gray else 'fine'])
                for _,size,loc in matches[:3]:
                    if loc is None: continue
                    t=fine_by_size[size]; th,tw=t[0].shape[:2]
                    x,y=loc[0]*2,loc[1]*2
                    x0=max(0,x-5); y0=max(0,y-5)
                    x1=min(view.shape[1],x+tw+6); y1=min(view.shape[0],y+th+6)
                    score,xy=_match(view[y0:y1,x0:x1],t); out[field]+=1
                    if xy is not None and score>best[0]: best=(score,size,(xy[0]+x0,xy[1]+y0))
                result.append({'character_id':cid,'score':max(-1.,best[0]),'coarse_score':cs,'size':best[1],'location':best[2],'resolution':entry['resolution']})
            return sorted(result,key=lambda v:(-v['score'],v['character_id']))
        def qualified(top,threshold,margin):
            if len(top)<2 or top[1]['score']<=-1.: return None,None
            gap=top[0]['score']-top[1]['score']
            return (top[0]['character_id'] if top[0]['score']>=threshold and gap>=margin else None),gap
        restricted=active is not None and any(e['resolution']==128 for e in self.entries.values())
        ranking=rank(restricted); top=refine(ranking,False)
        color,gap=qualified(top,SCORE_MIN,MARGIN_MIN)
        if restricted and (not color or top[0]['score']<HYBRID_COLOR_MIN):
            out['expanded']=True; ranking=rank(False); top=refine(ranking,False)
            color,gap=qualified(top,SCORE_MIN,MARGIN_MIN)
        out.update(top=top,margin=gap,candidate=color,mode='color' if color else None)
        if not color or top[0]['score']<HYBRID_COLOR_MIN:
            gt=refine(ranking,True); gc,gg=qualified(gt,GRAY_MIN,GRAY_MARGIN)
            out.update(gray_top=gt,gray_margin=gg)
            # Color and gray must at least agree on the top ID, even when
            # color confidence is insufficient. Never let gray override a color ID.
            if gc and top and top[0]['character_id']==gc:
                out.update(candidate=gc,mode='gray')
        out['reason']='experimental candidate' if out['candidate'] else 'insufficient score, margin or competitors'
        out['seconds']=time.perf_counter()-start
        return out
