/* 首帧前设好 data-theme，避免深色模式闪白（CSP 不允许内联脚本，所以单独一个同步小文件） */
(function () {
  var theme = 'auto';
  try { theme = localStorage.getItem('dl_theme') || 'auto'; } catch (e) {}
  if (theme !== 'light' && theme !== 'dark') theme = 'auto';
  var dark = theme === 'dark' || (theme === 'auto' && window.matchMedia && matchMedia('(prefers-color-scheme: dark)').matches);
  document.documentElement.setAttribute('data-theme', dark ? 'dark' : 'light');
  var meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute('content', dark ? '#0E0E0E' : '#F2EFE8');
  var cs = document.querySelector('meta[name="color-scheme"]');
  if (cs) cs.setAttribute('content', theme === 'auto' ? 'light dark' : theme);
  function systemLang() {
    var list = (navigator.languages && navigator.languages.length) ? navigator.languages : [navigator.language || ''];
    for (var i = 0; i < list.length; i++) {
      var tag = String(list[i] || '').toLowerCase();
      if (tag === 'zh' || tag.indexOf('zh-') === 0 || tag.indexOf('zh_') === 0) return 'zh';
      if (tag === 'en' || tag.indexOf('en-') === 0 || tag.indexOf('en_') === 0) return 'en';
    }
    return 'en';
  }
  var langPref = 'auto';
  try { langPref = localStorage.getItem('dl_lang') || 'auto'; } catch (e) {}
  var lang = (langPref === 'zh' || langPref === 'en') ? langPref : systemLang();
  document.documentElement.lang = lang === 'zh' ? 'zh-CN' : 'en';
  var titleEl = document.querySelector('title[data-i18n-title]');
  if (titleEl) {
    var titles = {
      zh: {'idx.titleDoc': '下载站', 'login.docTitle': '下载站 · 登录', 'set.docTitle': '下载站 · 设置', 'live.titleDoc': '游戏直播 · DL—SITE'},
      en: {'idx.titleDoc': 'Downloads', 'login.docTitle': 'Downloads · Sign in', 'set.docTitle': 'Downloads · Settings', 'live.titleDoc': 'Game streaming · DL—SITE'},
    };
    var tk = titleEl.getAttribute('data-i18n-title');
    if (tk && titles[lang] && titles[lang][tk]) document.title = titles[lang][tk];
  }
  // 进场动画：跨页 View Transition 接管时不重复播放；不支持的浏览器用 CSS 退回方案
  var root = document.documentElement;
  var reduce = window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches;
  if (reduce) return;
  if ('onpagereveal' in window) {
    window.addEventListener('pagereveal', function (event) { if (!event.viewTransition) root.classList.add('page-enter'); });
  } else {
    root.classList.add('page-enter');
  }
})();
