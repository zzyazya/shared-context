const paths = {
  refresh: 'M20 10a8 8 0 0 0-14-3L3 10m0-6v6h6m-5 4a8 8 0 0 0 14 3l3-3m0 6v-6h-6',
  bug: 'M7 10a5 5 0 0 1 10 0v6a5 5 0 0 1-10 0zM9 6 7 3m8 3 2-3M7 11l-4-3m4 6H2m5 3-4 3m14-9 4-3m-4 6h5m-5 3 4 3M7 11h10m-5 0v9',
  image: 'M3 4h18v16H3zM3 17l6-6 5 5 3-3 4 4M16 8a1.5 1.5 0 1 1-3 0 1.5 1.5 0 1 1 3 0',
  video: 'M3 5h13v14H3zM16 10l5-3v10l-5-3',
  document: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0M3 12h18M12 3q-8 9 0 18 8-9 0-18',
  home: 'M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z',
  work: 'M10 4H5a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2h13a2 2 0 0 0 2-2v-7M8 11l4 4 9-11',
  designs: 'M3 8l5-5h8l5 5-9 13zM3 8h18M8 8l4-5 4 5-4 13z',
  docs: 'M12 6C10 4 6 3 2 4v15c4-1 8 0 10 2 2-2 6-3 10-2V4c-4-1-8 0-10 2v15',
  skill: 'M13 2 4 14h7l-1 8 10-13h-8z',
  rules: 'M12 2 4 5v6q0 7 8 11 8-4 8-11V5zM8.5 11l2.5 2.5 5-5',
  workflow: 'M3 3h6v6H3zM15 15h6v6h-6zM6 9v6q0 3 3 3h6m-6-12h6q3 0 3 3v2',
  methods: 'M9 18h6m-5 3h4M9 15c0-2-4-2-4-7a7 7 0 0 1 14 0c0 5-4 5-4 7M10 9l2 2 2-2m-2 2v3',
  terms: 'M5 5h6v7q0 5-6 7l-1-3q4-1 4-4H4V5zM15 5h6v7q0 5-6 7l-1-3q4-1 4-4h-4V5z',
  lens: 'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0zM16 8l-2 6-6 2 2-6z',
  talk: 'M4 4h16q2 0 2 2v10q0 2-2 2h-9l-6 4v-4H4q-2 0-2-2V6q0-2 2-2zM7 9h10M7 13h6',
  feedback: 'M3 13l3-9h12l3 9v6q0 1-1 1H4q-1 0-1-1zM3 13h5l2 3h4l2-3h5M12 2v8m-3-3 3 3 3-3',
  users: 'M16 21v-2a5 5 0 0 0-5-5H8a5 5 0 0 0-5 5v2M13.5 7a4 4 0 1 1-8 0 4 4 0 1 1 8 0M17 3a4 4 0 0 1 0 8m1 3a5 5 0 0 1 3 5v2',
  activity: 'M3 11a9 9 0 1 1 2 7M3 4v7h6m3-4v6l3 2',
  saved: 'M6 3h12a1 1 0 0 1 1 1v17l-7-4-7 4V4a1 1 0 0 1 1-1z',
  flag: 'M5 21V4c5-5 9 5 15 0v10c-6 5-10-5-15 0',
  calendar: 'M5 5h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2zM7 3v5m10-5v5M3 11h18',
  search: 'M17 10.5a6.9 6.9 0 1 1-13.8 0 6.9 6.9 0 0 1 13.8 0zM16 16l5 5',
  bell: 'M5 10a7 7 0 0 1 14 0c0 4 1 6 2 7H3c1-1 2-3 2-7zm5 10a2.5 2.5 0 0 0 4 0',
  menu: 'M3 5h18M3 12h18M3 19h18',
  panel: 'M5 4h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V6q0-2 2-2zM9 4v16',
  right: 'M9 6l6 6-6 6',
  down: 'M6 9l6 6 6-6',
  switch: 'M8 9l4-4 4 4M8 15l4 4 4-4',
  close: 'M6 6l12 12M18 6 6 18',
  check: 'M4 12l5 5 11-11',
  help: 'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M9 9a3 3 0 1 1 5 2c-1 1-2 1-2 3m0 3v.2',
  map: 'M3 6l6-3 6 3 6-3v15l-6 3-6-3-6 3zM9 3v15m6-12v15',
  box: 'M3 7l9-5 9 5v10l-9 5-9-5zM3 7l9 5 9-5m-9 5v10M7.5 4.5l9 5',
  sun: 'M17 12a5 5 0 1 1-10 0 5 5 0 1 1 10 0M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19m0-14-1.5 1.5m-11 11L5 19',
  paw: 'M7 14q5-9 10 0c4 6 0 8-5 6-5 2-9 0-5-6zM10 5a1.6 2.2 0 1 1-3.2 0A1.6 2.2 0 1 1 10 5zm7 0a1.6 2.2 0 1 1-3.2 0A1.6 2.2 0 1 1 17 5zM5.5 10a1.5 2 0 1 1-3 0 1.5 2 0 1 1 3 0zm16 0a1.5 2 0 1 1-3 0 1.5 2 0 1 1 3 0z',
  link: 'M10 13a5 5 0 0 0 7 0l3-3a5 5 0 0 0-7-7l-2 2m3 6a5 5 0 0 0-7 0l-3 3a5 5 0 0 0 7 7l2-2',
  chart: 'M4 20v-6m7 6V4m7 16V9',
  layers: 'M2 7l10-5 10 5-10 5zM2 12l10 5 10-5M2 17l10 5 10-5',
  changes: 'M6 3v12m0 0a3 3 0 1 0 3 3m-3-3a3 3 0 0 1 3 3m9-12a3 3 0 1 0-3-3m3 3a3 3 0 0 1-3-3m3 3v3a4 4 0 0 1-4 4H9',
  folder: 'M3 6a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z',
  plus: 'M12 5v14M5 12h14',
  trash: 'M4 7h16m-10 4v6m4-6v6M6 7l1 13a2 2 0 0 0 2 2h6a2 2 0 0 0 2-2l1-13M9 7V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v3',
}

export function icon(name, size = 18, filled = false) {
  return `<svg class="icon" aria-hidden="true" width="${size}" height="${size}" viewBox="0 0 24 24" fill="${filled ? 'currentColor' : 'none'}" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="${paths[name]}"/></svg>`
}

const portraits = [
  ['#ffd8c4', '#3d3341', '#eb9075', 'bob'],
  ['#c5e4fa', '#243451', '#567cbd', 'short'],
  ['#e4d5f7', '#653e43', '#9679b9', 'bun'],
  ['#c5e4d7', '#31394b', '#45908d', 'glasses'],
  ['#f8dbe3', '#914c38', '#d48693', 'bob'],
  ['#ffe6ae', '#503731', '#eaaa54', 'short'],
  ['#cbd3ff', '#393659', '#717ec3', 'bun'],
  ['#d1dee9', '#403c48', '#454d6d', 'glasses'],
]

export function avatar(member, size = 30) {
  const [bg, hair, shirt, style] = portraits[member.avatar]
  return `<svg class="avatar" role="img" aria-label="${member.title}" viewBox="0 0 48 48" width="${size}" height="${size}">
    <rect width="48" height="48" fill="${bg}"/>
    ${style === 'bun' ? `<circle cx="28" cy="10" r="8" fill="${hair}"/>` : ''}
    <path fill="${hair}" d="${style === 'bob' ? 'M9 36Q6 8 23 8Q41 6 39 36L24 41Z' : 'M12 25Q8 8 23 8T36 25L32 31H17Z'}"/>
    <path fill="${shirt}" d="M6 49Q8 35 23 35Q39 35 42 49Z"/>
    <path fill="#edaf89" d="M20 31v6q4 6 8 0v-6"/>
    <path fill="#ffcfab" d="M14 22q-5-2-1 5l2 1q2 7 9 7t9-7q6-6 1-6l-2-7-14-2z"/>
    <path fill="${hair}" d="${style === 'short' || style === 'glasses' ? 'M13 24Q6 8 19 9L17 6Q39 5 35 24L31 17L21 20L23 17L15 21Z' : 'M12 25Q10 10 22 10Q36 8 36 24L28 15Q25 20 14 22L14 27Z'}"/>
    <path d="M19 23v1m10-1v1" stroke="#302735" stroke-width="2" stroke-linecap="round"/>
    <path d="M22 29q2 2 4 0" stroke="#aa5354" fill="none" stroke-linecap="round"/>
    ${style === 'glasses' ? '<g stroke="#363341" fill="none"><circle cx="19" cy="24" r="4"/><circle cx="29" cy="24" r="4"/><path d="M23 24h2"/></g>' : ''}
  </svg>`
}
