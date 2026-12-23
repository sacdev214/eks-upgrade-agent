/* In-page simulator that answers the same /api/* calls as ui/server.py, so the demo page is the real UI. */
(function(){
const SPEED = window.__SPEED || 1, sleep = ms => new Promise(r => setTimeout(r, ms / SPEED));
const VERS = [["1.30","extended","2026-11-26"],["1.31","extended","2026-11-26"],["1.32","extended","2027-03-23"],["1.33","standard","2026-07-29"],["1.34","standard","2026-12-02"],["1.35","standard","2027-03-27"]];
const STAGES = ["PRE-CHECK","CONTROL PLANE","ADD-ONS","NODE GROUPS","POST-CHECK"];
const LAB = {queued:"Queued",starting:"Starting",running:"Running",completed:"Completed",waiting_approval:"Waiting for approval",approved:"Approved",rejected:"Rejected",failed:"Failed",skipped:"Not needed",stopped:"Stopped"};
const W = {ver:"1.30", addons:{"vpc-cni":"v1.18.3-eksbuild.1","coredns":"v1.11.1-eksbuild.9","kube-proxy":"v1.30.0-eksbuild.2","aws-ebs-csi-driver":"v1.35.0-eksbuild.1"}, ng:{"ng-system":"1.30","ng-workers":"1.30","ng-legacy":"1.27"}, prev:null};
const ADD = m => ({"vpc-cni":`v1.${m-11}.0-eksbuild.1`,"coredns":`v1.11.${m-28}-eksbuild.2`,"kube-proxy":`v1.${m}.0-eksbuild.1`,"aws-ebs-csi-driver":`v1.${m+7}.0-eksbuild.1`});
const mi = v => +v.split(".")[1];
let st, calls, writes, stopFlag, pend = null, busy = false, first = true;
function fresh(){ st = {user:"demo.user", status:"idle", outcome:"", validation:{state:"idle",steps:[]}, events:[], gate:null, stages:STAGES.map(n=>({name:n,state:"queued"})), components:[], insights:[], summary:null, steps:[], postcheck:[], approvals:[], notes:[], continue_to:null, snapshot:null}; calls = writes = 0; stopFlag = false; }
fresh();
const now = () => new Date().toTimeString().slice(0,8);
const ev = (level,msg,kind="ENGINE",detail="") => st.events.push({t:now(),level,kind,msg,detail});
async function aws(cmd, ms=500, write=false){ calls++; if (write) writes++; await sleep(ms); st.events.push({t:now(),level:"ok",kind:"AWS",msg:"aws "+cmd+" --profile "+(st.p||""),detail:`OK · ${ms} ms · ${write?"WRITE":"read-only"}`}); }
const setStage = (n,s) => st.stages.find(x=>x.name===n).state = s;
async function gate(g){
  st.gate = g; setStage(g.stage,"waiting_approval"); ev("warn",`Waiting for a person at gate ${g.id}: ${g.title}`);
  const d = await new Promise(r => pend = r); st.gate = null; pend = null;
  if (g.confirm_name && d.confirm !== g.confirm_name) { ev("fail","Cluster name did not match. Gate stays closed.","GUARD"); return gate({...g, error:"The name you typed does not match."}); }
  ev(d.approved?"ok":"warn",`${st.user} ${d.approved?"approved":"rejected"} gate ${g.id}`,"YOU");
  st.approvals.push({gate:g.id,title:g.title,approved:d.approved,by:st.user});
  return d.approved;
}
async function validate({profile,cluster,region}){
  busy = true; fresh(); st.p = profile; first = first && true;
  const names = ["AWS profile found","Signed in","Account and identity allowed","Cluster exists","Available versions loaded"];
  st.validation = {state:"checking",message:"",steps:names.map(n=>({name:n,state:"pending",detail:""}))};
  const S = (i,s,d="") => st.validation.steps[i] = {name:names[i],state:s,detail:d};
  ev("info",`Validate: profile '${profile}', cluster '${cluster}', region ${region}`,"YOU");
  S(0,"run"); await sleep(500);
  if (profile !== "dev-profile" && profile !== "expired-sso") { S(0,"bad"); st.validation.state="failed"; st.validation.message=`AWS profile '${profile}' was not found on this machine. List yours with: aws configure list-profiles`; ev("fail",st.validation.message,"GUARD"); busy=false; return; }
  S(0,"ok","found"); S(1,"run"); await aws("sts get-caller-identity",600);
  if (profile === "expired-sso") { S(1,"bad"); st.validation.state="failed"; st.validation.message="Your AWS session has expired. Run: aws sso login --profile expired-sso, then validate again."; ev("fail",st.validation.message); busy=false; return; }
  const arn = "arn:aws:sts::111111111111:assumed-role/PlatformEngineer/demo.user";
  S(1,"ok",arn); S(2,"run"); await sleep(400); S(2,"ok","account 111111111111, role-session (no account allow-list set in policy.json)");
  ev("ok",`Signed in as ${arn} (account 111111111111)`,"GUARD");
  S(3,"run"); await aws(`eks describe-cluster --name ${cluster}`,600);
  if (cluster !== "stage-eks-01") { S(3,"bad"); st.validation.state="failed"; st.validation.message=`Cluster '${cluster}' was not found in account 111111111111, region ${region}. Check the profile, name and region.`; ev("fail",st.validation.message,"GUARD"); busy=false; return; }
  S(3,"ok",`version ${W.ver} · ACTIVE · extended support`); S(4,"run"); await aws("eks describe-cluster-versions",700);
  const cur = mi(W.ver), opts = [{version:W.ver,role:"current",status:"",label:`${W.ver} (current): align add-ons and node groups only`}];
  VERS.filter(v=>mi(v[0])>cur).forEach((v,i)=>opts.push({version:v[0],role:i===0?"next":"later",status:v[1],label:`${v[0]} · ${v[1]} support until ${v[2]}${i===0?" · next step":" · needs earlier steps first"}`}));
  S(4,"ok",`${opts.length-1} newer version(s) available`);
  st.validation.state = "ok"; st.validation.message = `Cluster found on ${W.ver}`; st.validation.identity = arn;
  st.validation.cluster = {name:cluster,version:W.ver,status:"ACTIVE",support:"extended"}; st.validation.options = opts;
  ev("ok",`Cluster is on ${W.ver} (ACTIVE). ${opts.length-1} newer version(s) offered by EKS.`); busy = false;
}
const beh = (a,b) => { if (a===b) return "up to date"; const x=a.replace(/^v/,"").split(/[.-]/), y=b.replace(/^v/,"").split(/[.-]/); return a.startsWith("v") ? (x[1]!==y[1] ? (+y[1]-+x[1])+" minor" : "2 patch") : (mi(b)-mi(a))+" minor"; };
async function run({target, final_target}){
  busy = true; const cur = W.ver, t = target, tm = mi(t);
  const mode = t === cur ? "align" : "upgrade"; st.status = "running"; st.target = t; st.continue_to = null; st.outcome = "";
  st.stages = STAGES.map(n=>({name:n,state:"queued"})); st.steps = []; st.events.push(); st.approvals = []; st.postcheck = []; st.summary = null; st.snapshot = null; st.notes = [];
  ev("info",`Run requested: ${cur} to ${t} (${mode})`,"YOU");
  ev("ok",`Guardrail: one minor step (${cur} to ${t}). Writes are blocked until you approve the upgrade.`,"GUARD");
  setStage("PRE-CHECK","starting"); await sleep(500); setStage("PRE-CHECK","running"); ev("info","Pre-check started. Reading add-ons, node groups and EKS Upgrade Insights. Nothing is changed.");
  await aws("eks describe-addon-versions (per add-on)",800); await aws("eks list-nodegroups / describe-nodegroup",600);
  const tg = ADD(tm), comps = [{name:"Control plane",kind:"control plane",current:cur,target:t}];
  Object.entries(W.addons).forEach(([n,v])=>comps.push({name:n,kind:"add-on",current:v,target:n==="eks-pod-identity-agent"?v:tg[n]}));
  comps.push({name:"eks-pod-identity-agent",kind:"add-on",current:"v1.3.4-eksbuild.1",target:"v1.3.4-eksbuild.1"});
  Object.entries(W.ng).forEach(([n,v])=>comps.push({name:n,kind:"node group",current:v,target:t}));
  comps.forEach(c=>{ c.upgrade = c.current!==c.target; c.behind = beh(c.current,c.target); c.note = c.name==="ng-legacy"?"custom AMI is not managed here, node replacement is yours":""; c.has_target = true; });
  st.components = comps;
  await aws(`eks list-insights --cluster-name stage-eks-01 (target ${t})`,900);
  const skewBad = Object.values(W.ng).some(v => tm - mi(v) > 3);
  const rows = [{name:`Deprecated APIs removed in Kubernetes v${t}`,status:"PASSING",reason:"No deprecated API calls seen in the audit window",rec:""},
    skewBad ? {name:"Kubelet version skew",status:"ERROR",reason:`Node group ng-legacy runs 1.27, which is ${tm-27} minor versions behind ${t}. The supported skew is 3.`,rec:"Upgrade or replace ng-legacy before upgrading the control plane."} : {name:"Kubelet version skew",status:"PASSING",reason:"All node groups are within the supported skew",rec:""},
    {name:"kube-proxy version skew",status:"PASSING",reason:"kube-proxy matches the control plane minor version",rec:""},
    {name:"EKS add-on version compatibility",status:"WARNING",reason:"4 add-ons are older than the default version for "+t,rec:"Upgrade the listed add-ons after the control plane upgrade."},
    {name:"Cluster health issues",status:"PASSING",reason:"No cluster health issues reported",rec:""}];
  const prev = W.prev;
  rows.forEach(r => { r.previous = prev ? (prev[r.name]||"not seen before") : null; r.changed = prev ? (prev[r.name] ? prev[r.name]!==r.status : false) : null; r.highlight = !!r.changed || r.status!=="PASSING"; });
  W.prev = Object.fromEntries(rows.map(r=>[r.name,r.status])); st.insights = rows;
  const counts = {}; rows.forEach(r=>counts[r.status]=(counts[r.status]||0)+1); const need = comps.filter(c=>c.upgrade).length;
  st.summary = {need,total:comps.length,counts,changed:rows.filter(r=>r.changed).map(r=>r.name),first_run:!prev,from:cur,to:t};
  st.notes = ["Only EKS add-ons and EKS managed node groups are covered. Self-managed nodes, Karpenter and Fargate are not.", "Demo data: this page is a simulation and talks to no AWS account."];
  ev("ok",`Pre-check done: ${need} of ${comps.length} components need an upgrade; ${rows.filter(r=>r.status==="ERROR").length} Insight(s) report ERROR`);
  setStage("PRE-CHECK","completed");
  if (!await gate({id:"G1",stage:"PRE-CHECK",title:"Approve the pre-check",summary:`Review the pre-upgrade summary and Insights for ${cur} to ${t}.`,details:["Components that need an upgrade: "+need,"Insights with ERROR: "+rows.filter(r=>r.status==="ERROR").length,"The PDF report has the full list"],labels:{approve:"Approve pre-check",reject:"Reject"},error:""}))
    { setStage("PRE-CHECK","rejected"); st.status="rejected"; st.outcome="Pre-check rejected. Nothing was changed."; busy=false; return; }
  setStage("PRE-CHECK","approved");
  if (!await gate({id:"G2",stage:"CONTROL PLANE",title:`Proceed with the upgrade to ${t}?`,summary:"Order: control plane, then add-ons, then node groups. Each of the last two asks again.",details:["A configuration snapshot is saved first. It covers EKS settings, not workloads or volumes.","EKS control plane upgrades cannot be reversed once they succeed.","Stop here is always allowed."],labels:{approve:"Start upgrade",reject:"Stop here"},confirm_name:"stage-eks-01",error:""}))
    { setStage("CONTROL PLANE","skipped"); st.status="rejected"; st.outcome="Stopped before any change. No write call was made."; busy=false; return; }
  st.snapshot = {path:"snapshots/stage-eks-01-pre-"+t+".json",addons:5,nodegroups:3}; await aws("eks describe-addon / describe-nodegroup (snapshot)",500);
  const step = async (stage,name,from,to,cmd) => { const s={id:name,stage,name,from,to,state:"running",note:"",elapsed:0,started:Date.now()/1000}; st.steps.push(s); const t0=Date.now(); await aws(cmd,300,true); await sleep(1800); s.state="done"; s.elapsed=Math.round((Date.now()-t0)*SPEED/1000); };
  setStage("CONTROL PLANE","running"); await step("CONTROL PLANE","Control plane",cur,t,`eks update-cluster-version --name stage-eks-01 --kubernetes-version ${t}`);
  W.ver = t; setStage("CONTROL PLANE","completed");
  const adds = comps.filter(c=>c.kind==="add-on"&&c.upgrade);
  setStage("ADD-ONS","waiting_approval");
  if (await gate({id:"G3",stage:"ADD-ONS",title:"Upgrade add-ons?",summary:`${adds.length} add-ons will move to the default version for ${t}, in this order.`,details:adds.map(a=>`${a.name}: ${a.current} to ${a.target}`).concat("Conflicts are never overwritten (--resolve-conflicts NONE)."),labels:{approve:"Upgrade add-ons",reject:"Skip add-ons"},error:""})) {
    setStage("ADD-ONS","running"); for (const a of adds){ await step("ADD-ONS",a.name,a.current,a.target,`eks update-addon --addon-name ${a.name} --resolve-conflicts NONE`); W.addons[a.name]=a.target; } setStage("ADD-ONS","completed");
  } else setStage("ADD-ONS","skipped");
  const ngs = comps.filter(c=>c.kind==="node group"&&c.upgrade);
  setStage("NODE GROUPS","waiting_approval");
  if (await gate({id:"G4",stage:"NODE GROUPS",title:"Roll node groups?",summary:"Nodes are replaced one batch at a time and pods are drained.",details:ngs.map(n=>`${n.name}: ${n.current} to ${n.target}`),labels:{approve:"Roll node groups",reject:"Skip node groups"},error:""})) {
    setStage("NODE GROUPS","running"); for (const n of ngs){ await step("NODE GROUPS",n.name,n.current,n.target,`eks update-nodegroup-version --nodegroup-name ${n.name}`); W.ng[n.name]=n.target; } setStage("NODE GROUPS","completed");
  } else setStage("NODE GROUPS","skipped");
  setStage("POST-CHECK","running"); await aws("eks describe-cluster / describe-addon / describe-nodegroup (post-check)",700);
  st.postcheck = [{name:"Control plane",status:"PASS",detail:`${t} · ACTIVE`},{name:"Add-ons ACTIVE",status:"PASS",detail:"all ACTIVE"},{name:"Node groups ACTIVE on target version",status:"PASS",detail:"all ACTIVE"},{name:"Nodes Ready (kubectl)",status:"PASS",detail:"9 nodes Ready (simulated)"},{name:"Pods running (kubectl)",status:"PASS",detail:"no pods pending or failing (simulated)"}];
  setStage("POST-CHECK","waiting_approval");
  await gate({id:"G5",stage:"POST-CHECK",title:"Sign off",summary:`The cluster is on ${t}.`,details:["All post-checks passed"],labels:{approve:"Sign off",reject:"Do not sign off"},error:""});
  setStage("POST-CHECK","approved"); st.status="done"; st.outcome="Upgrade completed and signed off";
  const fin = final_target || t; if (mi(fin) > mi(t)) st.continue_to = {next:"1."+(mi(t)+1), final:fin};
  ev("ok","Report saved: reports/stage-eks-01-upgrade-report.pdf and .md"); busy = false;
}
const real = window.fetch.bind(window);
window.fetch = async (url, opt) => {
  const j = o => ({json: async()=>o, status:200, ok:true});
  const body = opt && opt.body ? JSON.parse(opt.body) : {};
  if (url==="/api/state") return j({...st, calls, writes, config:{simulator:true,busy}});
  if (url==="/api/profiles") return j({profiles:[{name:"dev-profile",region:"ap-south-1"},{name:"prod-profile",region:"ap-south-1"},{name:"expired-sso",region:"ap-south-1"}],simulator:true});
  if (url==="/api/validate") { validate(body); return j({ok:true}); }
  if (url==="/api/run") { run(body); return j({ok:true}); }
  if (url==="/api/decide") { if (pend) pend({approved:body.approve,confirm:body.confirm,second:body.second}); return j({ok:true}); }
  if (url==="/api/stop") return j({ok:true});
  if (url==="/api/audit/verify") return j({ok:true,broken_at:null});
  return real(url,opt);
};
})();
