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
  wind: 'rgba(252, 253, 255, .95)',
  windExport: 'rgba(252, 253, 255,.9)',
  dotHalo: 'rgba(6,10,17,.85)',
};

export const DAY = {
  seaInner: '#f2f5f9',
  seaOuter: '#e6ebf2',
  provinceFill: '#fdfeff',
  cityLine: 'rgba(90,110,140,.16)',
  provinceWide: 'rgba(60,90,140,.14)',
  provinceThin: 'rgba(45,65,100,.42)',
  provinceLabel: 'rgba(35,50,75,.6)',
  provinceLabelSmall: 'rgba(35,50,75,.38)',
  cityLabel: 'rgba(35,50,75,.68)',
  placeLabel: 'rgba(35,50,75,.5)',
  wind: 'rgba(50, 66, 96, .8)',
  windExport: 'rgba(50, 66, 96,.75)',
  dotHalo: 'rgba(255,255,255,.9)',
};
