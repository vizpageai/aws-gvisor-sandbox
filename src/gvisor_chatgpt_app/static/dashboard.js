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
  $("#billing-plan").textContent=String(plan.name || plan || "free").replace(/^./,(value)=>value.toUpperCase());
  const cadence=account.billing_interval==="year" ? " · billed yearly" : account.has_active_subscription ? " · billed monthly" : "";
  $("#billing-status").textContent=`Subscription: ${account.subscription_status || "none"}${cadence}`;
  $("#billing-used").textContent=formatMoney(used);
  $("#billing-remaining").textContent=formatMoney(remaining);
  $("#billing-included").textContent=formatMoney(account.included_credit_remaining_usd);
  $("#billing-purchased").textContent=formatMoney(account.purchased_credit_remaining_usd);
  $("#billing-period").textContent=account.credit_period ? `Billing period ${account.credit_period}` : "Current billing period";
  $("#usage-fill").style.width=`${percent}%`;
  $(".usage-track").setAttribute("aria-valuenow", percent.toFixed(1));
  $("#billing-message").textContent=account.overage_enabled ? "Usage beyond credit may be billed." : "No overage billing. Running compute stops when credit is exhausted.";
  $("#manage-subscription").hidden=!account.can_manage_subscription;
  $("#plan-actions").hidden=Boolean(account.has_active_subscription);
  state.launchOffer=data.launch_offer || null;
  renderPlanPrices();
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
function billingInterval(){
  return document.querySelector('input[name="billing-interval"]:checked')?.value==="year" ? "year" : "month";
}
function planMoney(value){
  const amount=Number(value);
  return Number.isInteger(amount) ? `$${amount.toLocaleString("en-US")}` : `$${amount.toLocaleString("en-US",{minimumFractionDigits:2,maximumFractionDigits:2})}`;
}
function renderPlanPrices(){
  const yearly=billingInterval()==="year";
  const offer=state.launchOffer;
  document.querySelectorAll(".subscribe-plan").forEach((button)=>{
    const name=button.textContent.split(" · ")[0];
    const deal=offer?.prices?.[button.dataset.plan];
    let label=yearly ? `${planMoney(button.dataset.year)}/yr` : `${planMoney(button.dataset.month)}/mo`;
    if(deal) label=yearly ? `${planMoney(deal.first_year_usd)} first year` : `${planMoney(deal.monthly_usd)}/mo`;
    button.textContent=`${name} · ${label}`;
  });
  const note=$("#launch-offer");
  if(!note) return;
  note.hidden=!offer;
  if(offer){
    const ends=new Date(offer.ends_at*1000-1000).toLocaleDateString("en-US",{month:"long",day:"numeric",timeZone:"America/Los_Angeles"});
    note.innerHTML=yearly
      ? `<strong>Launch offer until ${escapeHtml(ends)}:</strong> first year at ${offer.yearly_saving_vs_monthly_percent}% off twelve monthly payments, then the standard annual price. Applied at checkout; a promo code replaces it.`
      : `<strong>Launch offer until ${escapeHtml(ends)}:</strong> ${offer.monthly_percent_off}% off for your first ${offer.monthly_discount_months} months, then the standard monthly price. Applied at checkout; a promo code replaces it.`;
  }
}
document.querySelectorAll('input[name="billing-interval"]').forEach((input)=>input.addEventListener("change",renderPlanPrices));
document.querySelectorAll(".subscribe-plan").forEach((button)=>button.addEventListener("click",()=>{
  const promotionCode=$("#promotion-code")?.value.trim() || "";
  openBilling("/dashboard/api/billing/checkout",{plan:button.dataset.plan,promotion_code:promotionCode,billing_interval:billingInterval()});
}));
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
window.addEventListener("hashchange",()=>{if(location.hash==="#credits") openCredits();});
if(location.hash==="#credits") requestAnimationFrame(openCredits);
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
