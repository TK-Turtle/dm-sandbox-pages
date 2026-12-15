(function () {
  var NOTICE_ID = "dm-sandbox-import-notice";
  var FALLBACK_TARGET = "https://tk-turtle.github.io/dm-sandbox-pages/card_inspector.html";
  function resolveTargetUrl() {
    try {
      var cur = document.currentScript;
      if (cur && cur.src) {
        return new URL("../card_inspector.html", cur.src).href;
      }
    } catch (e) {}
    return FALLBACK_TARGET;
  }
  function showNotice(message, isError, linkUrl) {
    var prev = document.getElementById(NOTICE_ID);
    if (prev) prev.remove();
    var bar = document.createElement("div");
    bar.id = NOTICE_ID;
    bar.style.cssText =
      "position:fixed;top:0;left:0;right:0;z-index:2147483647;" +
      "padding:12px 16px;font-family:sans-serif;font-size:14px;line-height:1.5;" +
      "display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;" +
      "box-shadow:0 4px 16px rgba(0,0,0,0.45);" +
      (isError
        ? "background:#7f1d1d;color:#fee2e2;border-bottom:2px solid #ef4444;"
        : "background:#0f172a;color:#e2e8f0;border-bottom:2px solid #3b82f6;");
    var textSpan = document.createElement("span");
    textSpan.textContent = message;
    bar.appendChild(textSpan);
    var actions = document.createElement("div");
    actions.style.cssText = "display:flex;align-items:center;gap:8px;";
    if (linkUrl) {
      var openBtn = document.createElement("a");
      openBtn.href = linkUrl;
      openBtn.target = "_blank";
      openBtn.rel = "noopener";
      openBtn.textContent = "デッキメーカーで開く →";
      openBtn.style.cssText =
        "background:#2563eb;color:#fff;padding:6px 12px;border-radius:6px;" +
        "text-decoration:none;font-weight:700;font-size:13px;";
      actions.appendChild(openBtn);
    }
    var closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.textContent = "✕";
    closeBtn.style.cssText =
      "background:rgba(255,255,255,0.14);color:#fff;border:none;border-radius:6px;" +
      "padding:4px 10px;cursor:pointer;font-size:13px;";
    closeBtn.onclick = function () {
      bar.remove();
    };
    actions.appendChild(closeBtn);
    bar.appendChild(actions);
    document.body.appendChild(bar);
  }
  function encodeBase64Url(str) {
    var bytes = new TextEncoder().encode(str);
    var bin = "";
    for (var i = 0; i < bytes.length; i++) {
      bin += String.fromCharCode(bytes[i]);
    }
    return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }
  function collectDeckCards(mainCards, cardDict) {
    var counts = new Map();
    var list = Array.isArray(mainCards) ? mainCards : [];
    for (var i = 0; i < list.length; i++) {
      var item = list[i];
      if (!item) continue;
      var cid = item.mainCardId != null ? item.mainCardId : item.cardId;
      if (cid == null) continue;
      var key = String(cid);
      counts.set(key, (counts.get(key) || 0) + 1);
    }
    var cards = [];
    var unresolved = [];
    counts.forEach(function (qty, cid) {
      var meta = cardDict && (cardDict[cid] || cardDict[Number(cid)]);
      var name = meta && meta.name ? String(meta.name).replace(/\s+/g, " ").trim() : "";
      if (name) {
        cards.push([name, qty]);
      } else {
        unresolved.push(cid);
      }
    });
    return { cards: cards, unresolved: unresolved };
  }
  function extractFromDeckMaker() {
    var path = window.location.pathname || "";
    var storeState = window.$nuxt && window.$nuxt.$store && window.$nuxt.$store.state;
    var cardDict = (storeState && storeState.dm && storeState.dm.cards) || {};
    var deckMatch = /^\/dm\/decks\/([0-9a-f-]{36})(?:\/edit)?\/?$/i.exec(path);
    if (deckMatch) {
      var deckId = deckMatch[1];
      var byIds = storeState && storeState.dmDeck && storeState.dmDeck.byIds;
      var deckObj = byIds && byIds[deckId];
      if (!deckObj) {
        return {
          ok: false,
          message: "デッキがまだ読み込まれていません。画面の表示完了後にもう一度押してください。",
        };
      }
      var res = collectDeckCards(deckObj.mainCards, cardDict);
      if (!res.cards.length) {
        return { ok: false, message: "メインデッキのカードが見つかりませんでした。" };
      }
      return {
        ok: true,
        payload: {
          name: (deckObj.name && String(deckObj.name).trim()) || "DECK MAKER デッキ",
          cards: res.cards,
          source: "deck-maker",
        },
      };
    }
    if (/^\/dm\/decks\/new\/?$/i.test(path)) {
      var raw = null;
      try {
        raw = window.localStorage.getItem("DMDeckEditState");
      } catch (e) {}
      if (!raw) {
        return {
          ok: false,
          message: "新規作成中のデッキが見つかりません。カードを追加してから押してください。",
        };
      }
      var draft = null;
      try {
        draft = JSON.parse(raw);
      } catch (e) {
        return { ok: false, message: "作成中デッキの読み込みに失敗しました。" };
      }
      var draftRes = collectDeckCards(draft && draft.mainCards, cardDict);
      if (!draftRes.cards.length) {
        return {
          ok: false,
          message: "メインデッキにカードが追加されていません。カードを追加してから押してください。",
        };
      }
      return {
        ok: true,
        payload: {
          name: (draft && draft.name && String(draft.name).trim()) || "DECK MAKER 新規デッキ",
          cards: draftRes.cards,
          source: "deck-maker",
        },
      };
    }
    return {
      ok: false,
      message: "DECK MAKER のデュエマデッキ画面（詳細・編集・新規作成）で実行してください。",
    };
  }
  var host = window.location.hostname || "";
  if (!/(^|\.)deck-maker\.com$/i.test(host)) {
    showNotice("このブックマークレットは DECK MAKER (deck-maker.com) のデュエマデッキ画面で実行してください。", true);
    return;
  }
  var extracted = extractFromDeckMaker();
  if (!extracted.ok) {
    showNotice("DMデッキ取込エラー: " + extracted.message, true);
    return;
  }
  var total = 0;
  for (var i = 0; i < extracted.payload.cards.length; i++) {
    total += extracted.payload.cards[i][1];
  }
  var encoded = encodeBase64Url(JSON.stringify(extracted.payload));
  var targetUrl = resolveTargetUrl() + "#dm-import=" + encoded;
  var opened = window.open(targetUrl, "_blank", "noopener");
  if (opened) {
    showNotice("「" + extracted.payload.name + "」（" + total + "枚）をデッキメーカーへ送信しました。", false, targetUrl);
  } else {
    showNotice("ポップアップがブロックされました。下のボタンから「" + extracted.payload.name + "」（" + total + "枚）を開いてください。", false, targetUrl);
  }
})();
