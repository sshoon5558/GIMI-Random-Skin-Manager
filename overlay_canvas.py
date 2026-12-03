"""Release Tcl callback commands as live canvas rows are redrawn."""
import tkinter as tk


class OverlayCanvas(tk.Canvas):
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.widget_bindings={}
        self.item_bindings={}
        self.groups={}
        self.owners={}

    def bind(self, sequence=None, func=None, add=None):
        if callable(func) and not add:
            previous=self.widget_bindings.pop(sequence,None)
            if previous is not None:self.unbind(sequence,previous)
        command=super().bind(sequence,func,add)
        if callable(func) and not add:self.widget_bindings[sequence]=command
        return command

    def bind_item(self, tag, sequence, func, *, group=None):
        bindings=self.item_bindings.setdefault(tag,{})
        if sequence in bindings:self.tag_unbind(tag,sequence,bindings[sequence])
        bindings[sequence]=self.tag_bind(tag,sequence,func)
        if group is not None:
            self.groups.setdefault(group,set()).add(tag)
            self.owners[tag]=group

    def delete(self,*tags):
        if 'all' in tags:
            removed=list(self.item_bindings)
            self.groups.clear()
        else:
            removed=set(tags)
            for tag in tags:removed.update(self.groups.pop(tag,()))
        for tag in removed:
            owner=self.owners.pop(tag,None)
            if owner in self.groups:
                self.groups[owner].discard(tag)
                if not self.groups[owner]:del self.groups[owner]
            for sequence,command in self.item_bindings.pop(tag,{}).items():
                self.tag_unbind(tag,sequence,command)
        super().delete(*tags)
