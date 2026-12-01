"use strict";

const byId = id => document.getElementById(id);
const fmt = new Intl.NumberFormat("ko-KR");
const dateFmt = new Intl.DateTimeFormat("ko-KR", {
  timeZone: "Asia/Seoul", month: "long", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit",
  hourCycle: "h23",
});
const labels = {
  BIRTHDAY: "생일", ANNIVERSARY: "기념일", GRADUATION_OR_ADMISSION: "졸업·입학", GRATITUDE: "감사",
  CONGRATULATIONS_OR_ENCOURAGEMENT: "축하·응원", CONFESSION_OR_PROPOSAL: "고백·프로포즈",
  COMFORT_OR_MEMORIAL: "위로·추모", HOUSEWARMING_OR_BUSINESS_OPENING: "집들이·개업",
  DECOR_OR_PERSONAL_COLLECTION: "인테리어·개인 소장", OTHER: "기타", SELF: "본인", PARTNER: "연인·배우자",
  PARENTS: "부모님", FAMILY_OR_RELATIVE: "가족·친척", FRIEND_OR_ACQUAINTANCE: "친구·지인",
  TEACHER_OR_COWORKER: "선생님·직장 동료", CLIENT_OR_ORGANIZATION: "거래처·단체",
  BOUQUET: "꽃다발", FLOWER_BASKET: "꽃바구니", VASE_ARRANGEMENT: "화병 꽃꽂이", POTTED_PLANT: "화분·식물",
  WREATH: "화환", WALK_IN: "즉석 구매", RESERVATION: "사전 예약", PICKUP: "매장 수령", DELIVERY: "배송",
};

const state = { overview: null, snapshot: null, cursors: [null], next: null, rating: "", busy: false, allTags: false };
let retryTimer;

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

async function read(path) {
  const response = await fetch(path, {cache: "no-store", headers: {Accept: "application/json"}});
  if (!response.ok || response.status === 202) {
    const error = new Error("요청을 완료하지 못했습니다.");
    error.status = response.status;
    throw error;
  }
  return response.json();
}

function setNotice(text = "") {
  byId("notice").textContent = text;
  byId("notice").hidden = !text;
}

function setBusy(busy) {
  state.busy = busy;
  byId("refresh").disabled = busy;
  byId("rating-filter").disabled = busy || !state.overview;
  byId("prev-page").disabled = busy || state.cursors.length <= 1;
  byId("next-page").disabled = busy || state.next == null;
  byId("review-list").setAttribute("aria-busy", String(busy));
}

function bars(target, items, showStars = false) {
  const list = document.createDocumentFragment();
  const max = Math.max(1, ...items.map(item => item.count));
  for (const {label, count} of items) {
    const row = element("div", "bar-row");
    const name = element("span", "bar-label");
    if (showStars) {
      const star = element("span", "star", "★");
      star.setAttribute("aria-hidden", "true");
      name.append(star);
    }
    name.append(document.createTextNode(label));
    const track = element("span", "bar-track");
    track.setAttribute("aria-hidden", "true");
    const fill = element("span", "bar-fill");
    fill.style.width = (100 * count / max) + "%";
    track.append(fill);
    row.append(name, track, element("span", "bar-value", fmt.format(count) + "건"));
    list.append(row);
  }
  if (!items.length) list.append(element("p", "muted", "집계된 항목이 없습니다."));
  byId(target).replaceChildren(list);
}

function showKeywords() {
  const keys = [...state.overview.keywords].sort((a,b) => b.count - a.count);
  const visible = state.allTags ? keys : keys.slice(0, 5);
  bars("keyword-chart", visible.map(item => ({label: item.keyword, count: item.count})));
  const more = byId("more-tags");
  more.hidden = keys.length <= 5;
  more.disabled = false;
  more.setAttribute("aria-expanded", String(state.allTags));
  more.textContent = state.allTags ? "접기" : "전체 보기";
}

function showTokens(t) {
  const data = t || {};
  const total = data.input != null && data.output != null ? data.input + data.output : null;
  for (const [id, value] of Object.entries({
    "token-total": total, "token-input": data.input, "token-output": data.output,
    "token-cached": data.cachedInput, "token-reasoning": data.reasoningOutput,
  })) {
    byId(id).textContent = value == null ? "—" : fmt.format(value);
  }
  if (total == null) {
    byId("token-coverage").textContent = "작성기를 새 버전으로 다시 시작하면 토큰 계측이 시작됩니다. 이전 실행의 사용량은 미집계입니다.";
    return;
  }
  const coverage = data.completedBatches == null || data.coveredBatches == null ? "" :
    " · 완료 묶음 " + fmt.format(data.completedBatches) + "개 중 " + fmt.format(data.coveredBatches) + "개 계측";
  byId("token-coverage").textContent = "기록된 실행 " + fmt.format(data.measuredRuns || 0) + "회" + coverage;
}

function showOverview(data) {
  state.overview = data;
  const rejected = data.exactDuplicates + data.semanticDuplicates;
  const decisions = data.accepted + rejected;
  const percent = data.target ? data.accepted / data.target * 100 : 0;
  byId("last-update").textContent = dateFmt.format(new Date(data.updatedAt)) + " 기준 · 한국 시간";
  byId("accepted").textContent = fmt.format(data.accepted);
  byId("progress").value = Math.min(100, percent);
  byId("progress-text").textContent = percent.toFixed(1) + "%";
  byId("target").textContent = "목표 " + fmt.format(data.target) + "건";
  byId("acceptance").textContent = decisions ? (100 * data.accepted / decisions).toFixed(1) + "%" : "—";
  byId("rejected").textContent = fmt.format(rejected);
  byId("writing").textContent = fmt.format(data.writingBatches);
  byId("waiting").textContent = fmt.format(data.pendingBatches);
  bars("rating-chart", [...data.ratings].sort((a,b) => b.rating - a.rating)
    .map(item => ({label: item.rating + "점", count: item.count})), true);
  showKeywords();
  showTokens(data.tokens);
}

function reviewBadges(values, label, kind) {
  const list = element("ul", "review-badges");
  list.setAttribute("aria-label", label);
  list.setAttribute("role", "list");
  for (const value of values) list.append(element("li", "review-badge " + kind, value));
  return list;
}

function showReviews(rows) {
  const list = document.createDocumentFragment();
  for (const row of rows) {
    const article = element("article", "review");
    const heading = element("div", "review-heading");
    const rating = element("p", "rating");
    const stars = element("span", "rating-stars", "★".repeat(row.rating));
    stars.setAttribute("aria-hidden", "true");
    rating.append(stars, document.createTextNode(row.rating + "점"));
    heading.append(rating, element("span", "record", "채택 #" + fmt.format(row.decisionId)));
    const ctx = row.visitContext || {};
    const meta = [ctx.purpose, ctx.recipient, ctx.productType, ctx.orderMethod, ctx.fulfillmentMethod]
      .filter(Boolean).map(value => labels[value] || value);
    if (ctx.customMade) meta.push("맞춤 제작");
    article.append(heading, element("p", "review-body", row.content));
    if (meta.length) article.append(reviewBadges(meta, "방문 맥락", "context-badge"));
    if (row.keywords.length) article.append(reviewBadges(row.keywords, "키워드", "keyword-badge"));
    list.append(article);
  }
  if (!rows.length) list.append(element("p", "empty muted", "표시할 채택 리뷰가 없습니다."));
  byId("review-list").replaceChildren(list);
}

async function loadPage(asOf, cursors, rating) {
  const params = new URLSearchParams({asOf, limit: "5"});
  if (rating) params.set("rating", rating);
  if (cursors[cursors.length - 1] != null) params.set("before", cursors[cursors.length - 1]);
  const page = await read("/api/reviews?" + params);
  showReviews(page.rows);
  state.snapshot = asOf;
  state.cursors = cursors;
  state.rating = rating;
  state.next = page.nextCursor;
  byId("page-number").textContent = fmt.format(cursors.length) + "페이지";
}

function showError(error) {
  const initializing = error.status === 202 || error.status === 503;
  if (initializing) {
    setNotice("작업 큐 집계를 준비하고 있습니다. 잠시 후 다시 확인합니다.");
    clearTimeout(retryTimer);
    retryTimer = setTimeout(() => refresh(false), 4000);
  } else {
    setNotice("데이터를 불러오지 못했습니다. 잠시 후 새로고침하세요.");
  }
}

async function refresh(resetPage) {
  if (state.busy) return;
  clearTimeout(retryTimer);
  setBusy(true);
  try {
    const data = await read("/api/overview");
    showOverview(data);
    if (resetPage || state.cursors.length === 1) await loadPage(data.asOf, [null], state.rating);
    setNotice();
  } catch (error) {
    showError(error);
  } finally {
    setBusy(false);
  }
}

async function movePage(asOf, cursors, rating) {
  if (state.busy) return;
  setBusy(true);
  try {
    await loadPage(asOf, cursors, rating);
    setNotice();
  } catch (error) {
    byId("rating-filter").value = state.rating;
    showError(error);
  } finally {
    setBusy(false);
  }
}

byId("refresh").addEventListener("click", () => refresh(true));
byId("more-tags").addEventListener("click", () => {state.allTags = !state.allTags; showKeywords();});
byId("rating-filter").addEventListener("change", event => movePage(state.overview.asOf, [null], event.target.value));
byId("next-page").addEventListener("click", () => {
  if (state.next != null) movePage(state.snapshot, [...state.cursors, state.next], state.rating);
});
byId("prev-page").addEventListener("click", () => {
  if (state.cursors.length > 1) movePage(state.snapshot, state.cursors.slice(0,-1), state.rating);
});
setInterval(() => {
  if (byId("auto-refresh").checked && !document.hidden) refresh(false);
}, 30000);
refresh(true);
