"""A narrow, theme-aware scrollbar with an optional fixed gutter."""
import tkinter as tk

class AutoScroll(tk.Canvas):
    def __init__(self,parent,view,theme,width=7,*,reserve_track=False):
        super().__init__(parent,width=width,bg=theme['panel'],bd=0,highlightthickness=0)
        self.view=view;self.theme=theme;self.fractions=(0.,1.);self.drag=None
        self.visible_override=None
        self.reserve_track=reserve_track;self.needed=False;self.thumb_box=None
        self.thumb=self.create_rectangle(0,0,0,0,fill=self.theme['muted'],outline='',state='hidden')
        self.bind('<Configure>',lambda e:self.paint());self.bind('<Button-1>',self.press);self.bind('<B1-Motion>',self.move);self.bind('<ButtonRelease-1>',lambda e:setattr(self,'drag',None))
        view.configure(yscrollcommand=self.set,yscrollincrement=1)
        if reserve_track:self.pack(side='right',fill='y',before=view)
    def set(self,first,last):
        self.fractions=(float(first),float(last));needed=self.fractions[1]-self.fractions[0]<.9999
        if self.visible_override is not None:needed=self.visible_override
        self.needed=needed
        if not self.reserve_track:
            if needed and not self.winfo_manager():self.pack(side='right',fill='y',before=self.view)
            elif not needed and self.winfo_manager():self.pack_forget();self.view.yview_moveto(0)
        self.paint()
    def bounds(self):
        a,b=self.fractions;h=max(1,self.winfo_height());length=min(h,max(14,(b-a)*h));top=(h-length)*a/max(1e-9,1-(b-a));return top,length
    def paint(self):
        box=None
        if self.needed:
            top,length=self.bounds();box=(1,round(top),max(2,self.winfo_width()-1),round(top+length))
        if box==self.thumb_box:return
        if (box is None)!=(self.thumb_box is None):
            self.itemconfigure(self.thumb,state='hidden' if box is None else 'normal')
        if box is not None:self.coords(self.thumb,*box)
        self.thumb_box=box
    def press(self,e):
        if not self.needed:return
        top,length=self.bounds();self.drag=e.y-top if top<=e.y<=top+length else length/2;self.move(e)
    def move(self,e):
        if self.drag is None:return
        _,length=self.bounds();span=self.fractions[1]-self.fractions[0];fraction=(e.y-self.drag)/max(1,self.winfo_height()-length)*(1-span);self.view.yview_moveto(max(0,min(1-span,fraction)))

def wheel_view(view,delta):
    a,b=view.yview()
    if b-a>=.9999:view.yview_moveto(0);return 'break'
    view.yview_scroll((-1 if delta>0 else 1)*max(20,min(100,view.winfo_height()//8)),'units');return 'break'

def sync_region(view,inner,item,stretch=False,*,tail=0):
    if stretch:view.itemconfigure(item,width=max(1,view.winfo_width()))
    h=inner.winfo_reqheight()+tail
    view.configure(scrollregion=(0,0,max(1,view.winfo_width()),max(h,view.winfo_height())))
    if h<=view.winfo_height():view.yview_moveto(0)
