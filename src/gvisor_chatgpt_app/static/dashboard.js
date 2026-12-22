"use strict";

const state = { overview: null };
const $ = (selector) => document.querySelector(selector);
const escapeHtml = (value) => String(value ?? "").replace(/[&<>'"]/g, (character) => ({"&":"&amp;","<":"&lt;",">":"&gt;","'":"&#39;",'"':"&quot;"})[character]);
const formatBytes = (bytes) => { const value=Number(bytes||0); if(value<1024)return `${value} B`; if(value<1048576)return `${(value/1024).toFixed(1)} KB`; if(value<1073741824)return `${(value/1048576).toFixed(1)} MB`; return `${(value/1073741824).toFixed(1)} GB`; };
const formatMoney = (value) => `$${Number(value || 0).toFixed(2)}`;

async function api(path, options={}) {
  const headers={"Accept":"application/json", ...(options.headers || {})};
  if(options.body) headers["Content-Type"]="application/json";
  const response = await fetch(path, {...options, headers, credentials:"same-origin"});
  if (response.status === 401) { location.assign("/dashboard/login"); throw new Error("Session expired"); }
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || "Request failed");
  return payload;
}

function statusBadge(item) {
  const active = item.ready || (!["Stopped","Failed","Unknown"].includes(item.phase) && !item.stopped);
  return `<span class="badge ${active ? "" : "off"}">${escapeHtml(item.phase || (active ? "Running" : "Stopped"))}</span>`;
}

function renderOverview(data) {
  state.overview=data;
  $("#sandbox-count").textContent=data.sandboxes.length;
  $("#storage-count").textContent=data.storage.length;
  $("#plan-name").textContent=data.account?.plan?.name || data.account?.plan || "Free";
  const account=data.account || {};
  const plan=account.plan || {};
  const used=Number(account.used_credit_usd || 0);
  const remaining=Number(account.remaining_credit_usd ?? account.available_credit_usd ?? 0);
  const funded=used+remaining;
  const percent=funded>0 ? Math.min(100, Math.max(0, used/funded*100)) : 0;
  $("#credit-remaining").textContent=formatMoney(remaining);
  state.launchOffer=data.launch_offer || null;
  renderBilling(account, used, remaining, percent);
  $("#credit-remaining").closest(".stat")?.classList.toggle("low", remaining<1);
  const sandboxBody=$("#sandbox-rows");
  sandboxBody.innerHTML=data.sandboxes.length ? data.sandboxes.map((item)=>{
    const storageProfile=item.storage?.type === "persistent" ? "Persistent" : item.storage?.type === "disposable" ? "Disposable" : "Temporary";
    return `<tr><td><strong>${escapeHtml(item.sandbox)}</strong></td><td>${statusBadge(item)}</td><td>${storageProfile}</td><td>${escapeHtml(item.gpu?.type || "CPU")}</td></tr>`;
  }).join("") : `<tr><td colspan="4" class="empty">No sandboxes yet. Create one from ChatGPT or Claude using the connected MCP app.</td></tr>`;
  const storageBody=$("#storage-rows");
  storageBody.innerHTML=data.storage.length ? data.storage.map((item)=>`<tr><td><strong>${escapeHtml(item.storage)}</strong></td><td>${escapeHtml(item.size)}</td><td>${escapeHtml(item.phase)}</td><td>${escapeHtml(item.active_sandboxes.join(", ") || "Not attached")}</td></tr>`).join("") : `<tr><td colspan="4" class="empty">No persistent storage on this plan.</td></tr>`;
  const select=$("#workspace-sandbox");
  const persistentSandboxes=new Set(data.storage.flatMap((item)=>item.active_sandboxes));
  select.innerHTML=`<option value="">Select a sandbox</option>`+data.sandboxes.filter((item)=>item.ready&&persistentSandboxes.has(item.sandbox)).map((item)=>`<option value="${escapeHtml(item.sandbox)}">${escapeHtml(item.sandbox)}</option>`).join("");
}

async function openBilling(path, body={}, message=$("#billing-message"), buttons=[]) {
  message.classList.remove("error");
  message.textContent="Opening Stripe…";
  try {
    const data=await api(path,{method:"POST",body:JSON.stringify(body)});
    const destination=data.portal_url || data.checkout_url;
    if(!destination) throw new Error("Stripe did not return a destination");
    location.assign(destination);
  } catch(error) {
    message.textContent=error.message;
    message.classList.add("error");
    buttons.forEach((button)=>{button.disabled=false;});
  }
}

async function loadOverview() {
  try { renderOverview(await api("/dashboard/api/overview")); }
  catch(error) { $("#sandbox-rows").innerHTML=`<tr><td colspan="4" class="empty error">${escapeHtml(error.message)}</td></tr>`; }
}

async function loadS3() {
  const prefix=$("#s3-prefix").value.trim();
  const target=$("#s3-rows"); target.classList.add("loading");
  try {
    const data=await api(`/dashboard/api/s3?prefix=${encodeURIComponent(prefix)}`);
    target.innerHTML=data.objects.length ? data.objects.map((item)=>`<tr><td><button class="link-button s3-open" data-path="${escapeHtml(item.path)}">${escapeHtml(item.path)}</button></td><td>${formatBytes(item.bytes)}</td><td>${escapeHtml(item.modified || "")}</td></tr>`).join("") : `<tr><td colspan="3" class="empty">No objects under this prefix.</td></tr>`;
  } catch(error) { target.innerHTML=`<tr><td colspan="3" class="empty error">${escapeHtml(error.message)}</td></tr>`; }
  finally { target.classList.remove("loading"); }
}

async function viewS3(path) {
  const viewer=$("#s3-viewer"); viewer.textContent="Loading…";
  try { const data=await api(`/dashboard/api/s3/text?path=${encodeURIComponent(path)}`); viewer.textContent=data.content; }
  catch(error) { viewer.textContent=error.message; viewer.classList.add("error"); }
}

async function viewWorkspace() {
  const sandbox=$("#workspace-sandbox").value;
  const path=$("#workspace-path").value.trim();
  const viewer=$("#workspace-viewer"); viewer.classList.remove("error");
  if(!sandbox || !path){viewer.textContent="Choose a running sandbox and enter a path inside /workspace.";return;}
  viewer.textContent="Loading…";
  try { const data=await api(`/dashboard/api/workspace/text?sandbox=${encodeURIComponent(sandbox)}&path=${encodeURIComponent(path)}`); viewer.textContent=data.content; }
  catch(error) { viewer.textContent=error.message; viewer.classList.add("error"); }
}

document.querySelectorAll(".tab").forEach((button)=>button.addEventListener("click",()=>{
  document.querySelectorAll(".tab,.panel").forEach((element)=>element.classList.remove("active"));
  button.classList.add("active"); document.getElementById(button.dataset.panel).classList.add("active");
}));
$("#s3-refresh")?.addEventListener("click",loadS3);
$("#s3-rows")?.addEventListener("click",(event)=>{const button=event.target.closest(".s3-open");if(button)viewS3(button.dataset.path);});
$("#workspace-open")?.addEventListener("click",viewWorkspace);
$("#manage-subscription")?.addEventListener("click",()=>openBilling("/dashboard/api/billing/portal"));
const PLAN_PRICES={personal:{month:10,year:100},builder:{month:25,year:250},advanced:{month:40,year:400}};
state.interval="month";
function billingInterval(){ return state.interval==="year" ? "year" : "month"; }
function planMoney(value){
  const amount=Number(value);
  return Number.isInteger(amount) ? `$${amount.toLocaleString("en-US")}` : `$${amount.toLocaleString("en-US",{minimumFractionDigits:2,maximumFractionDigits:2})}`;
}
function formatDate(seconds){
  return new Date(seconds*1000).toLocaleDateString("en-US",{month:"short",day:"numeric",year:"numeric"});
}
function titleCase(value){ return String(value || "").replace(/^./,(letter)=>letter.toUpperCase()); }

function renderBilling(account, used, remaining, percent){
  const plan=account.plan || {};
  const name=typeof plan==="string" ? plan : plan.name || "free";
  const status=String(account.subscription_status || "none");
  const paid=Boolean(account.has_active_subscription);
  const pastDue=["past_due","unpaid","incomplete"].includes(status);
  $("#billing-plan").textContent=titleCase(name);
  const badge=$("#billing-badge");
  badge.className=`pill ${paid ? "ok" : pastDue ? "warn" : "muted"}`;
  badge.textContent=paid ? (status==="trialing" ? "Trial" : "Active") : pastDue ? "Payment due" : "";
  badge.hidden=!paid && !pastDue;
  const yearly=account.billing_interval==="year";
  const parts=[];
  if(paid){
    parts.push(yearly ? "Billed yearly" : "Billed monthly");
    if(account.renews_at) parts.push(`Renews ${formatDate(account.renews_at)}`);
  } else if(pastDue){
    parts.push("Your last payment did not go through. Update your card to keep your plan.");
  } else {
    parts.push(`${planMoney(plan.included_credit_usd ?? 0.8)} of compute credit every month`);
  }
  $("#billing-status").textContent=parts.join(" · ");
  const perks=[
    `${plan.concurrent_sandboxes ?? 1} concurrent sandbox${(plan.concurrent_sandboxes ?? 1)===1 ? "" : "es"}`,
    plan.max_run_hours ? `${plan.max_run_hours}-hour maximum run` : "Unlimited run duration",
    plan.gpu ? "GPU access" : "CPU sandboxes",
    plan.ebs_gib ? `${plan.ebs_gib} GB workspace` : null,
    `${plan.s3_gib ?? 1} GB object storage`,
    plan.postgres_mib ? `${plan.postgres_mib>=1024 ? `${plan.postgres_mib/1024} GB` : `${plan.postgres_mib} MB`} PostgreSQL` : null,
  ].filter(Boolean);
  $("#plan-perks").innerHTML=perks.map((perk)=>`<li>${escapeHtml(perk)}</li>`).join("");
  $("#manage-subscription").hidden=!account.can_manage_subscription;
  $("#manage-subscription").textContent=pastDue ? "Update payment" : "Manage billing";
  $("#upgrade-link").hidden=paid || pastDue;
  $("#sub-foot").textContent=paid
    ? "Change plan, update your card, see invoices, or cancel in the Stripe billing portal. Cancelling keeps your plan until the end of the paid period."
    : "Payments are handled by Stripe. ATL never sees your card.";
  $("#plans").hidden=paid || pastDue;
  $("#billing-used").textContent=formatMoney(used);
  $("#billing-remaining").textContent=formatMoney(remaining);
  $("#billing-included").textContent=formatMoney(account.included_credit_remaining_usd);
  $("#billing-purchased").textContent=formatMoney(account.purchased_credit_remaining_usd);
  $("#billing-period").textContent=account.credit_period ? `Period ${account.credit_period}` : "";
  $("#usage-fill").style.width=`${percent}%`;
  $(".usage-track").setAttribute("aria-valuenow", percent.toFixed(1));
  const low=remaining<=0 || (used+remaining>0 && remaining/(used+remaining)<0.2);
  $(".usage-card").classList.toggle("low", low);
  $("#billing-message").textContent=low
    ? "Credit is almost gone. Add credits to keep compute running."
    : "Plan credit is used first, then purchased credit. Purchased credit never expires.";
  renderPlanPrices();
}

function renderPlanPrices(){
  const yearly=billingInterval()==="year";
  const offer=state.launchOffer;
  document.querySelectorAll("[data-dash-interval] [data-interval]").forEach((button)=>{
    const on=button.dataset.interval===billingInterval();
    button.setAttribute("aria-checked",String(on)); button.tabIndex=on?0:-1;
  });
  $("#annual-save").textContent=offer ? "Save 40%" : "2 months free";
  document.querySelectorAll(".plan-option").forEach((card)=>{
    const prices=PLAN_PRICES[card.dataset.plan];
    const deal=offer?.prices?.[card.dataset.plan];
    const price=card.querySelector("[data-price]"), was=card.querySelector("[data-was]");
    const per=card.querySelector("[data-per]"), sub=card.querySelector("[data-sub]");
    if(yearly){
      const now=deal ? deal.first_year_usd : prices.year;
      price.textContent=planMoney(now);
      was.textContent=planMoney(prices.month*12); was.hidden=false;
      per.textContent=deal ? "/first year" : "/year";
      sub.textContent=deal
        ? `About ${planMoney(Math.round(now/12*100)/100)}/month, then ${planMoney(prices.year)}/year`
        : `About ${planMoney(Math.round(prices.year/12*100)/100)}/month, 2 months free`;
    } else {
      price.textContent=planMoney(deal ? deal.monthly_usd : prices.month);
      was.textContent=planMoney(prices.month); was.hidden=!deal;
      per.textContent="/month";
      sub.textContent=deal ? `For your first ${offer.monthly_discount_months} months, then ${planMoney(prices.month)}/month` : "Billed monthly, cancel any time";
    }
  });
  const note=$("#launch-offer");
  note.hidden=!offer;
  if(offer){
    const ends=new Date(offer.ends_at*1000-1000).toLocaleDateString("en-US",{month:"long",day:"numeric",timeZone:"America/Los_Angeles"});
    note.innerHTML=`<strong>Launch offer until ${escapeHtml(ends)}.</strong> ${offer.monthly_percent_off}% off monthly plans for ${offer.monthly_discount_months} months, or ${offer.yearly_saving_vs_monthly_percent}% off your first year. Applied automatically at checkout.`;
  }
}
document.querySelectorAll("[data-dash-interval] [data-interval]").forEach((button,index,all)=>{
  button.addEventListener("click",()=>{state.interval=button.dataset.interval; renderPlanPrices();});
  button.addEventListener("keydown",(event)=>{
    if(!["ArrowLeft","ArrowRight"].includes(event.key)) return;
    event.preventDefault(); const next=all[(index+1)%all.length];
    state.interval=next.dataset.interval; renderPlanPrices(); next.focus();
  });
});
document.querySelectorAll(".subscribe-plan").forEach((button)=>button.addEventListener("click",()=>{
  const promotionCode=$("#promotion-code")?.value.trim() || "";
  const buttons=[...document.querySelectorAll(".subscribe-plan")];
  buttons.forEach((item)=>{item.disabled=true;});
  openBilling("/dashboard/api/billing/checkout",{plan:button.dataset.plan,promotion_code:promotionCode,billing_interval:billingInterval()},$("#checkout-message"),buttons);
}));
$("#upgrade-link")?.addEventListener("click",(event)=>{
  event.preventDefault();
  const plans=$("#plans");
  plans.scrollIntoView({behavior:matchMedia("(prefers-reduced-motion: reduce)").matches?"auto":"smooth",block:"start"});
  plans.focus({preventScroll:true});
});
(()=>{
  const notices={subscribed:"You already have a subscription. Change plans in Manage billing.",checkout:"Checkout could not be opened. Please choose a plan again."};
  const notice=notices[new URLSearchParams(location.search).get("notice")];
  if(notice){ const box=$("#billing-notice"); box.textContent=notice; box.hidden=false; history.replaceState(null,"",location.pathname+location.hash); }
})();
function showTab(panelId){
  document.querySelectorAll(".tab,.panel").forEach((element)=>element.classList.remove("active"));
  document.querySelector(`.tab[data-panel="${panelId}"]`)?.classList.add("active");
  document.getElementById(panelId)?.classList.add("active");
}
function openCredits(){
  const card=$("#credits");
  if(!card) return;
  showTab("billing-panel");
  card.scrollIntoView({behavior:matchMedia("(prefers-reduced-motion: reduce)").matches?"auto":"smooth",block:"center"});
  card.focus({preventScroll:true});
  card.classList.remove("flash"); void card.offsetWidth; card.classList.add("flash");
}
$("#add-credits-stat")?.addEventListener("click",(event)=>{event.preventDefault(); history.replaceState(null,"","#credits"); openCredits();});
window.addEventListener("hashchange",()=>{if(location.hash==="#credits") openCredits(); else if(location.hash==="#billing") showTab("billing-panel");});
if(location.hash==="#credits") requestAnimationFrame(openCredits);
if(location.hash==="#billing") showTab("billing-panel");
document.querySelectorAll(".buy-credit").forEach((button)=>button.addEventListener("click",()=>{
  const packs=[...document.querySelectorAll(".buy-credit")];
  packs.forEach((pack)=>{pack.disabled=true;});
  openBilling("/dashboard/api/billing/credits",{amount_usd:Number(button.dataset.amount)},$("#credit-message"),packs);
}));
const SMALL_SANDBOX_USD_HOUR=0.08;
function customCreditAmount(){
  const raw=($("#credit-amount")?.value || "").trim();
  if(!/^\d+(\.\d{1,2})?$/.test(raw)) return {error:"Enter an amount like 50 or 42.50."};
  const amount=Number(raw);
  if(amount<1 || amount>1000) return {error:"Enter an amount from $1 to $1,000."};
  return {amount};
}
$("#credit-amount")?.addEventListener("input",()=>{
  const hint=$("#credit-amount-hint"); const {amount}=customCreditAmount();
  hint.classList.remove("error");
  hint.textContent=amount ? `${formatMoney(amount)} · about ${Math.floor(amount/SMALL_SANDBOX_USD_HOUR).toLocaleString()} hours of a small sandbox.` : "$1 to $1,000.";
});
$("#credit-custom")?.addEventListener("submit",(event)=>{
  event.preventDefault();
  const hint=$("#credit-amount-hint"); const {amount,error}=customCreditAmount();
  if(error){ hint.textContent=error; hint.classList.add("error"); $("#credit-amount").focus(); return; }
  const controls=[...document.querySelectorAll(".buy-credit"), ...document.querySelectorAll("#credit-custom button")];
  controls.forEach((control)=>{control.disabled=true;});
  openBilling("/dashboard/api/billing/credits",{amount_usd:amount},$("#credit-message"),controls);
});
if($("#sandbox-rows")){ loadOverview(); loadS3(); }
