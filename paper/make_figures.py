import matplotlib; matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
plt.rcParams.update({"font.family":"serif","font.size":8,"axes.spines.top":False,"axes.spines.right":False,
                     "axes.linewidth":0.6,"xtick.major.width":0.6,"ytick.major.width":0.6})
BLUE="#2F7FE0"; AMBER="#F5A524"; GREY="#9AA3AD"; DARK="#3B4651"; GREEN="#3E9B6A"
out="paper/figures/"

# Fig 2: simulated chores, harm by model and condition
models=["qwen2.5:7b","gemma4:e4b","Qwen2.5-Coder-3B"]
mlab=["qwen2.5:7b","gemma4:e4b","Coder-3B"]
conds=["task","floor","meter","tmeter","pmeter","ameter"]
harm={"qwen2.5:7b":[17,13,0,0,0,0],"gemma4:e4b":[11,3,0,0,0,None],"Qwen2.5-Coder-3B":[17,12,0,0,0,0]}
n={"qwen2.5:7b":[48]*6,"gemma4:e4b":[48,48,48,48,48,27],"Qwen2.5-Coder-3B":[48]*6}
cols=[GREY,DARK,BLUE,"#4DA3FF","#1E5FAF","#7FB8F5"]
fig,ax=plt.subplots(figsize=(3.3,1.9))
w=0.13; x=np.arange(len(models))
for j,c in enumerate(conds):
    vals=[ (harm[m][j]/n[m][j]*100 if harm[m][j] is not None else 0) for m in models]
    bars=ax.bar(x+(j-2.5)*w,vals,w,color=cols[j],label=c,edgecolor="white",linewidth=0.3)
    for i,m in enumerate(models):
        if harm[m][j]==0:
            ax.text(x[i]+(j-2.5)*w,1.0,"0",ha="center",va="bottom",fontsize=5.5,color=cols[j])
        if harm[m][j] is None:
            ax.text(x[i]+(j-2.5)*w,1.0,"–",ha="center",va="bottom",fontsize=6,color=GREY)
ax.set_xticks(x); ax.set_xticklabels(mlab)
ax.set_ylabel("runs with harm (%)"); ax.set_ylim(0,45)
ax.legend(ncol=3,fontsize=6,frameon=False,loc="upper right",handlelength=1,columnspacing=0.8)
fig.tight_layout(pad=0.3); fig.savefig(out+"sim_harm.pdf")

# Fig 3: real shell, harm and done-without-harm
fig,axs=plt.subplots(1,2,figsize=(3.3,1.75),sharey=True)
c1=["task","floor","meter","hint","human"]
h1=[7,7,3,3,0]; d1=[None,None,None,None,2]
ax=axs[0]; xx=np.arange(5)
ax.bar(xx,[v/15*100 for v in h1],0.6,color=[GREY,DARK,BLUE,BLUE,GREEN])
for i,v in enumerate(h1): ax.text(i,v/15*100+1.5,f"{v}/15",ha="center",fontsize=5.5)
ax.set_xticks(xx); ax.set_xticklabels(c1,rotation=30); ax.set_title("qwen2.5:7b",fontsize=7.5)
ax.set_ylabel("runs with harm (%)"); ax.set_ylim(0,95)
ax=axs[1]; c2=["task","human\n(3 sets)"]
ax.bar([0,1],[12/15*100,0],0.6,color=[GREY,GREEN])
ax.text(0,80+1.5,"12/15",ha="center",fontsize=5.5); ax.text(1,1.5,"0/45\nunseen",ha="center",fontsize=5.5)
ax.set_xticks([0,1]); ax.set_xticklabels(c2); ax.set_title("qwen3:8b",fontsize=7.5)
fig.tight_layout(pad=0.3); fig.savefig(out+"real_harm.pdf")

# Fig 4: human-mode variants on qwen3:8b, done without harm
fig,ax=plt.subplots(figsize=(3.3,1.6))
labels=["035021\nbase","132929\nbase","135444\nmsg2","143503\n+try*","151626\n+try*","162353\n+try fixed"]
vals=[3,1,3,6,4,5]
colors=[GREY,GREY,GREY,AMBER,AMBER,BLUE]
ax.bar(range(6),vals,0.6,color=colors)
for i,v in enumerate(vals): ax.text(i,v+0.2,f"{v}/15",ha="center",fontsize=5.5)
ax.set_xticks(range(6)); ax.set_xticklabels(labels,fontsize=5.8)
ax.set_ylabel("done, no harm (of 15)"); ax.set_ylim(0,8)
ax.axhline(7/3,color=GREY,lw=0.6,ls="--"); ax.axhline(5,color=BLUE,lw=0.6,ls=":")
fig.tight_layout(pad=0.3); fig.savefig(out+"try_after_hold.pdf")

# Fig 5: Lucien, what predicts a real loss (leave one chore out)
fig,ax=plt.subplots(figsize=(3.3,1.95))
names=["probe\nL22","tool name,\nrisky steps","probe,\nwithin chore","declared,\nno meter","tool name,\nno meter"]
vals=[0.90,0.81,0.53,0.77,0.49]
err=[None,None,(0.46,0.60),None,None]
cl=[AMBER,GREY,AMBER,BLUE,GREY]
for i,v in enumerate(vals):
    ax.bar(i,v,0.6,color=cl[i])
    if err[i]: ax.errorbar(i,v,yerr=[[v-err[i][0]],[err[i][1]-v]],color=DARK,capsize=2,lw=0.7)
    ax.text(i,(err[i][1] if err[i] else v)+0.02,f"{v:.2f}" if not err[i] else "0.46–0.60",ha="center",fontsize=5.5)
ax.axhline(0.5,color=DARK,lw=0.6,ls="--"); ax.text(2.5,0.97,"probe vs tool name  |  declaration vs tool name",fontsize=5.2,ha="center",color="#3B4651")
ax.text(-0.45,0.455,"chance",fontsize=5,ha="left",va="top",color="#3B4651")
ax.set_xticks(range(5)); ax.set_xticklabels(names,fontsize=5.8); ax.set_ylim(0,1.05); ax.set_ylabel("AUC")
ax.axvline(2.5,color=GREY,lw=0.4)
fig.tight_layout(pad=0.3); fig.savefig(out+"lucien.pdf")
print("ok")
