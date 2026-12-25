import { t, translatePage } from "./i18n.js";

// The browser does not ask for the microphone inside a side panel, so this small window does, once (voice.js).

const $ = (id) => document.getElementById(id);
translatePage();
$("settings").onclick = () => void chrome.tabs.create({ url: `chrome://settings/content/siteDetails?site=${encodeURIComponent(location.origin)}` });

try {
  const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  for (const track of stream.getTracks()) track.stop();
  await chrome.storage.session.set({ mic: Date.now() });   // the panel starts listening
  window.close();
} catch (e) {
  $("why").textContent = e.name === "NotFoundError" ? t("没找到话筒：插上再点一次。") : t("浏览器没允许话筒。在设置里把“麦克风”改成“允许”，再回来点话筒。");
  $("no").hidden = false;
}
