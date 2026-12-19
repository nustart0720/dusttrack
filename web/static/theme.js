// 日间/夜间两套画布配色。界面面板走 CSS 变量（style.css 里按 html[data-theme]
// 切换），地图画布上的颜色在这里集中给出，画的时候按当前主题取。

export function currentTheme() {
  return document.documentElement.dataset.theme === 'day' ? DAY : NIGHT;
}

export const NIGHT = {
  seaInner: '#0b1322',
  seaOuter: '#05080e',
  provinceFill: '#121a29',
  cityLine: 'rgba(196,214,240,.13)',
  provinceWide: 'rgba(86,150,235,.2)',
  provinceThin: 'rgba(214,226,245,.5)',
  provinceLabel: 'rgba(233,238,247,.62)',
  provinceLabelSmall: 'rgba(233,238,247,.36)',
  cityLabel: 'rgba(233,238,247,.66)',
  placeLabel: 'rgba(233,238,247,.46)',
  labelHalo: 'rgba(6,10,17,.86)',  // 文字底下的一圈底色，让字压在边界和色块上也读得出
  wind: 'rgba(252, 253, 255, .95)',
  windExport: 'rgba(252, 253, 255,.9)',
  dotHalo: 'rgba(6,10,17,.85)',
  valueText: 'rgba(233,238,247,.92)',
  hollow: 'rgba(233,238,247,.22)',  // 这一刻没有读数的站点
  hoverRing: 'rgba(233,238,247,.85)',
};

export const DAY = {
  seaInner: '#f2f5f9',
  seaOuter: '#e6ebf2',
  provinceFill: '#fdfeff',
  cityLine: 'rgba(90,110,140,.16)',
  provinceWide: 'rgba(60,90,140,.14)',
  provinceThin: 'rgba(45,65,100,.42)',
  provinceLabel: 'rgba(35,50,75,.62)',
  provinceLabelSmall: 'rgba(35,50,75,.4)',
  cityLabel: 'rgba(35,50,75,.7)',
  placeLabel: 'rgba(35,50,75,.56)',
  labelHalo: 'rgba(255,255,255,.9)',
  wind: 'rgba(48, 72, 112, .5)',
  windUnder: 'rgba(120, 150, 200, .16)',
  windExport: 'rgba(52, 76, 118,.7)',
  dotHalo: 'rgba(255,255,255,.9)',
  valueText: 'rgba(28, 42, 66, .95)',
  hollow: 'rgba(60,80,115,.3)',
  hoverRing: 'rgba(40,70,120,.8)',
};
