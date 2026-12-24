// visor3d.js — visualizador e miniaturas dos modelos extraídos (usa o three.js de ferramentas/three).
import * as THREE from 'three';
import { GLTFLoader } from './three/loaders/GLTFLoader.js';
import { OBJLoader } from './three/loaders/OBJLoader.js';
import { OrbitControls } from './three/controls/OrbitControls.js';

const MINIATURA_MAX = { cenarios: 120e6 }, MINIATURA_PADRAO = 25e6;  // modelos maiores só abrem na página própria

async function carregar(url, tipo) {
  if (tipo === 'obj') return { scene: await new OBJLoader().loadAsync(url), animations: [] };
  const g = await new GLTFLoader().loadAsync(url);
  return { scene: g.scene, animations: g.animations };
}

// Animações da Unreal vêm sem malha: o modelo é carregado junto e o clipe se liga pelos nomes dos ossos.
async function carregarItem({ url, tipo, modelo }) {
  if (tipo === 'personagem') return carregarPersonagem(url);
  if (!modelo) return carregar(url, tipo);
  const [m, a] = await Promise.all([carregar(modelo, 'glb'), carregar(url, 'glb')]);
  return { scene: m.scene, animations: a.animations };
}

const arquivo = rel => new URL('f/' + rel.split('/').map(encodeURIComponent).join('/'), import.meta.url).href;

// Personagem: várias peças, cada uma com sua cópia do esqueleto, movidas juntas pelo mesmo clipe.
async function carregarPersonagem(url) {
  const { pecas } = await (await fetch(url)).json();
  const scene = new THREE.Group(), animations = [];
  const ligar = async p => {
    if (!p.objeto) {
      const g = await carregar(arquivo(p.rel), 'glb');
      p.objeto = g.scene;
      if (!animations.length) animations.push(...g.animations);
      scene.add(p.objeto);
    }
    p.objeto.visible = true;
    return p.objeto;
  };
  const faltas = (await Promise.allSettled(pecas.filter(p => p.ligada).map(ligar))).filter(r => r.status === 'rejected');
  if (!scene.children.length) throw faltas[0]?.reason ?? Error('nenhuma peça');
  return { scene, animations, pecas, ligar };
}

// Só as trilhas dos ossos que a peça tem; o resto geraria um aviso por osso.
function clipePara(objeto, clipe) {
  const nomes = new Set();
  objeto.traverse(o => nomes.add(o.name));
  return new THREE.AnimationClip(clipe.name, clipe.duration, clipe.tracks.filter(t => nomes.has(t.name.slice(0, t.name.lastIndexOf('.')))));
}

function cenaCom(objeto) {
  const cena = new THREE.Scene();
  cena.background = new THREE.Color(0x12171b);
  cena.add(new THREE.HemisphereLight(0xffffff, 0x445566, 2.2));
  const sol = new THREE.DirectionalLight(0xffffff, 2);
  sol.position.set(2, 3, 4);
  cena.add(sol, objeto);
  return cena;
}

// No cenário, peças perdidas longe do mapa (fundo, horizonte) não contam no enquadramento.
function limites(objeto, cenario) {
  objeto.updateMatrixWorld(true);
  const caixa = new THREE.Box3(), caixas = [];
  objeto.traverse(o => {
    if (!o.isMesh) return;
    if (o.isSkinnedMesh) { o.skeleton.update(); o.computeBoundingBox(); }
    else o.geometry.computeBoundingBox();
    const b = (o.isSkinnedMesh ? o.boundingBox : o.geometry.boundingBox).clone().applyMatrix4(o.matrixWorld);
    if (isFinite(b.min.x) && isFinite(b.max.x)) { caixa.union(b); caixas.push(b); }
  });
  if (cenario && caixas.length > 8) {
    const c = new THREE.Vector3(), corte = {};
    for (const e of ['x', 'y', 'z']) {
      const v = caixas.map(b => b.getCenter(c)[e]).sort((a, b) => a - b);
      const [p, q] = [v[Math.floor(v.length * .05)], v[Math.floor(v.length * .95)]], folga = (q - p) * .15 + 1;
      corte[e] = [p - folga, q + folga];
    }
    caixa.intersect(new THREE.Box3(new THREE.Vector3(corte.x[0], corte.y[0], corte.z[0]), new THREE.Vector3(corte.x[1], corte.y[1], corte.z[1])));
  }
  return caixa.isEmpty() ? new THREE.Box3(new THREE.Vector3(-1, -1, -1), new THREE.Vector3(1, 1, 1)) : caixa;
}

function enquadrar(camera, objeto, cenario) {
  const caixa = limites(objeto, cenario), centro = caixa.getCenter(new THREE.Vector3());
  const raio = Math.max(caixa.getSize(new THREE.Vector3()).length() / 2, 1e-4);
  const dist = raio / Math.sin(THREE.MathUtils.degToRad(camera.fov / 2)) / Math.min(1, camera.aspect);
  camera.near = raio / 500; camera.far = dist + raio * 200;
  camera.position.copy(centro).add(new THREE.Vector3(0.55, cenario ? 0.9 : 0.35, 1).normalize().multiplyScalar(dist * (cenario ? 0.72 : 1.02)));
  camera.lookAt(centro);
  camera.updateProjectionMatrix();
  return { centro, raio, caixa };
}

function descartar(objeto) {
  objeto.traverse(o => {
    o.geometry?.dispose();
    for (const m of [o.material].flat()) { m?.map?.dispose(); m?.dispose?.(); }
    o.skeleton?.dispose();
  });
}

// Mapa de textura: cada material com suas imagens e as peças do modelo (UV) desenhadas por cima.
const LADO_MAPA = 1024, TRIANGULOS_MAPA = 150000;
const TIPOS_MAPA = [['map', 'Cor'], ['normalMap', 'Relevo'], ['emissiveMap', 'Brilho'], ['roughnessMap', 'Aspereza'], ['aoMap', 'Sombra']];

function mapaDeTextura(raiz, $) {
  let grupos = [], atual = null, tipo = 'map', antes = null;
  const quadro = $('mapa-quadro'), ctx = quadro.getContext('2d');

  const juntar = () => {
    const por = new Map();
    raiz.traverseVisible(o => {
      if (!o.isMesh) return;
      [o.material].flat().forEach((m, i) => {
        // no cenário, cada objeto traz sua cópia do material: iguais viram um item só
        const mapa = antes?.has(m) ? antes.get(m).mapa : m.emissiveMap;
        const k = [(m.name || '').toLowerCase(), m.color?.getHexString(), m.opacity, ...[m.map, m.normalMap, mapa].map(t => t?.source.uuid)].join('|');
        if (!por.has(k)) por.set(k, { m, todos: new Set(), nome: m.name || 'sem nome', malhas: new Map() });
        por.get(k).todos.add(m);
        const g = por.get(k).malhas;
        if (!g.has(o.geometry)) g.set(o.geometry, Array.isArray(o.material) ? i : -1);  // cópias da mesma peça contam uma vez
      });
    });
    return [...por.values()].sort((a, b) => !!b.m.map - !!a.m.map || a.nome.localeCompare(b.nome));
  };

  const fundo = (c, lado, m, t) => {
    const img = m[t]?.image;
    c.clearRect(0, 0, lado, lado);
    if (img) return c.drawImage(img, 0, 0, lado, lado);
    c.fillStyle = m.color ? '#' + m.color.getHexString() : '#888';
    c.fillRect(0, 0, lado, lado);
  };

  // Uma textura pode se repetir várias vezes na peça: cada triângulo é trazido para dentro do quadro.
  const tracar = g => {
    let n = 0, cortou = false;
    ctx.beginPath();
    for (const [geo, indiceMaterial] of g.malhas) {
      const uv = geo.attributes.uv, ind = geo.index;
      if (!uv) continue;
      const faixas = indiceMaterial < 0 ? [{ start: 0, count: ind?.count ?? uv.count }] : geo.groups.filter(f => f.materialIndex === indiceMaterial);
      for (const f of faixas) for (let k = f.start; k + 2 < f.start + f.count; k += 3) {
        if (++n > TRIANGULOS_MAPA) { cortou = true; break; }
        const v = [0, 1, 2].map(d => ind ? ind.getX(k + d) : k + d);
        const x = v.map(i => uv.getX(i)), y = v.map(i => g.m.map && g.m.map.flipY ? 1 - uv.getY(i) : uv.getY(i));
        const dx = Math.floor(Math.min(...x) + 1e-4), dy = Math.floor(Math.min(...y) + 1e-4);
        ctx.moveTo((x[0] - dx) * LADO_MAPA, (y[0] - dy) * LADO_MAPA);
        ctx.lineTo((x[1] - dx) * LADO_MAPA, (y[1] - dy) * LADO_MAPA);
        ctx.lineTo((x[2] - dx) * LADO_MAPA, (y[2] - dy) * LADO_MAPA);
        ctx.closePath();
      }
    }
    const forca = n > 8000 ? .16 : .5;  // malha densa cobriria a imagem
    ctx.lineWidth = 1; ctx.strokeStyle = tipo === 'normalMap' ? `rgba(20,20,20,${forca})` : `rgba(0,230,255,${forca})`;
    ctx.stroke();
    return { n: Math.min(n, TRIANGULOS_MAPA), cortou };
  };

  const apagar = () => {
    antes?.forEach((a, m) => { m.emissive.copy(a.cor); m.emissiveMap = a.mapa; m.needsUpdate = true; });
    antes = null;
  };
  const destacar = g => {
    apagar();
    if (!$('mapa-destaque').checked) return;
    antes = new Map();
    for (const m of g.todos) if (m.emissive) {
      antes.set(m, { cor: m.emissive.clone(), mapa: m.emissiveMap });
      m.emissive.set(0xff7a00).multiplyScalar(.45); m.emissiveMap = null; m.needsUpdate = true;
    }
  };

  const imagemDe = m => ({ map: m.map, emissiveMap: antes?.has(m) ? antes.get(m).mapa : m.emissiveMap, normalMap: m.normalMap, roughnessMap: m.roughnessMap, aoMap: m.aoMap, color: m.color });
  const desenhar = () => {
    const m = imagemDe(atual.m), tipos = TIPOS_MAPA.filter(([t]) => m[t]);
    if (!m[tipo]) tipo = tipos[0]?.[0] ?? 'map';
    $('mapa-tipos').replaceChildren(...tipos.map(([t, nome]) => {
      const b = document.createElement('button');
      b.textContent = nome; b.classList.toggle('ativa', t === tipo); b.ariaPressed = t === tipo;
      b.onclick = () => { tipo = t; desenhar(); };
      return b;
    }));
    quadro.width = quadro.height = LADO_MAPA;
    fundo(ctx, LADO_MAPA, m, tipo);
    const r = $('mapa-uv').checked ? tracar(atual) : null, img = m[tipo]?.image;
    $('mapa-nome').textContent = atual.nome;
    $('mapa-dados').textContent = [img ? `${img.width} × ${img.height}` : 'só cor, sem imagem', `${atual.malhas.size} peça${atual.malhas.size > 1 ? 's' : ''}`,
      r && (r.n ? `${r.n.toLocaleString('pt-BR')} triângulos${r.cortou ? ' (só os primeiros)' : ''}` : 'sem recorte (UV)')].filter(Boolean).join(' · ');
  };
  const escolher = g => {
    atual = g;
    destacar(g);
    desenhar();
    [...$('mapa-lista').children].forEach((b, i) => { b.classList.toggle('ativa', grupos[i] === g); if (grupos[i] === g) b.scrollIntoView({ block: 'nearest' }); });
  };
  const atualizar = () => {
    if ($('mapa').hidden) return;
    apagar();
    grupos = juntar();
    $('mapa-lista').replaceChildren(...grupos.map(g => {
      const b = document.createElement('button'), c = document.createElement('canvas');
      c.width = c.height = 64;
      const m = imagemDe(g.m);
      fundo(c.getContext('2d'), 64, m, m.map ? 'map' : m.emissiveMap ? 'emissiveMap' : 'map');
      b.title = g.nome; b.append(c, g.nome);
      b.onclick = () => escolher(g);
      return b;
    }));
    if (grupos.length) escolher(grupos.find(g => g.todos.has(atual?.m)) ?? grupos[0]);
  };
  $('mapa-abrir').onclick = () => {
    const abrirAgora = $('mapa').hidden;
    $('mapa').hidden = !abrirAgora;
    $('mapa-abrir').classList.toggle('ativa', abrirAgora);
    $('mapa-abrir').ariaExpanded = abrirAgora;
    document.querySelector('.area').classList.toggle('com-mapa', abrirAgora);
    abrirAgora ? atualizar() : apagar();
  };
  $('mapa-uv').onchange = () => atual && desenhar();
  $('mapa-destaque').onchange = () => atual && destacar(atual);
  $('mapa-baixar').onclick = () => quadro.toBlob(b => {
    const a = document.createElement('a');
    a.href = URL.createObjectURL(b); a.download = `${atual.nome}_${tipo === 'map' ? 'cor' : tipo}${$('mapa-uv').checked ? '_uv' : ''}.png`; a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 5000);
  });
  $('mapa-abrir').hidden = false;
  return { atualizar, escolherMaterial: m => { const g = !$('mapa').hidden && grupos.find(g => g.todos.has(m)); if (g) escolher(g); } };
}

export function miniaturas(seletor) {
  const fila = [];
  let ocupado = false, tela;
  async function proxima() {
    if (ocupado || !fila.length) return;
    ocupado = true;
    const el = fila.shift();
    try {
      tela ??= new THREE.WebGLRenderer({ antialias: true, preserveDrawingBuffer: true });
      tela.setSize(440, 360);
      const g = await carregarItem(el.dataset);
      if (g.animations.length) {
        const mix = new THREE.AnimationMixer(g.scene);
        mix.clipAction(g.animations[0]).play();
        mix.setTime(el.dataset.modelo ? g.animations[0].duration / 2 : 0);
      }
      const camera = new THREE.PerspectiveCamera(35, 440 / 360);
      enquadrar(camera, g.scene, el.dataset.cat === 'cenarios');
      tela.render(cenaCom(g.scene), camera);
      const img = new Image();
      img.src = tela.domElement.toDataURL('image/webp', 0.85);
      img.alt = '';
      el.replaceChildren(img);
      descartar(g.scene);
    } catch (e) { el.title = 'Sem prévia: ' + e.message; }
    ocupado = false;
    proxima();
  }
  const obs = new IntersectionObserver(vistos => {
    for (const v of vistos) if (v.isIntersecting) { obs.unobserve(v.target); fila.push(v.target); }
    proxima();
  }, { rootMargin: '150px' });
  document.querySelectorAll(seletor).forEach(e => { if (+e.dataset.tamanho < (MINIATURA_MAX[e.dataset.cat] ?? MINIATURA_PADRAO)) obs.observe(e); });
}

export async function abrir(palco, item) {
  const $ = id => document.getElementById(id);
  const g = await carregarItem(item), cenario = item.cat === 'cenarios';
  const cena = cenaCom(g.scene), camera = new THREE.PerspectiveCamera(35, 1);
  const tela = new THREE.WebGLRenderer({ antialias: true });
  tela.setPixelRatio(devicePixelRatio);
  palco.replaceChildren(tela.domElement);
  const giro = new OrbitControls(camera, tela.domElement);
  const medir = () => {
    const { clientWidth: l, clientHeight: a } = palco;
    camera.aspect = l / Math.max(a, 1); camera.updateProjectionMatrix(); tela.setSize(l, a);
  };
  medir();
  const { centro, raio, caixa } = enquadrar(camera, g.scene, cenario);
  giro.target.copy(centro); giro.update();
  new ResizeObserver(medir).observe(palco);
  const grade = new THREE.GridHelper(raio * 4, 20, 0x5a6874, 0x2b353d);
  grade.position.set(centro.x, caixa.min.y, centro.z);
  grade.visible = $('grade').checked;
  cena.add(grade);
  const ossos = new THREE.SkeletonHelper(g.scene);
  ossos.visible = false; cena.add(ossos);

  const contar = () => {
    let tri = 0, n = 0;
    g.scene.traverse(o => { if (o.isMesh) { n++; tri += (o.geometry.index?.count ?? o.geometry.attributes.position.count) / 3; } });
    $('dados').textContent = `${Math.round(tri).toLocaleString('pt-BR')} triângulos · ` +
      (cenario ? `${n} objetos` : `${Math.max(g.animations.length, lista.length)} animações`);
  };
  const separadas = item.modelo || cenario ? [] : await fetch(item.movimentos).then(r => r.json()).catch(() => []);
  const lista = [...g.animations.map((c, i) => ({ nome: `${c.name || 'animação ' + (i + 1)} (${c.duration.toFixed(1)}s)`, clipe: c })), ...separadas];
  contar();

  // Um mixer por peça: cada uma tem o próprio esqueleto.
  let partes = [], clipe = null, pausado = false, velocidade = 1, pedido = 0;
  const montar = tempo => {
    partes.forEach(p => { p.mix.stopAllAction(); p.mix.uncacheRoot(p.mix.getRoot()); });
    partes = !clipe ? [] : (g.pecas ? g.pecas.filter(p => p.objeto?.visible).map(p => p.objeto) : [g.scene]).map(o => {
      const mix = new THREE.AnimationMixer(o), acao = mix.clipAction(clipePara(o, clipe));
      acao.play(); acao.time = tempo; mix.update(0);
      return { mix, acao };
    });
    $('tempo').max = clipe?.duration ?? 0;
    $('controles').hidden = !clipe;
  };
  const tocar = async (a, botao) => {
    const meu = ++pedido;
    document.querySelectorAll('#clipes button').forEach(b => b.classList.toggle('ativa', b === botao));
    a.clipe ??= (await carregar(arquivo(a.rel), 'glb')).animations[0];
    if (meu !== pedido) return;  // outra foi escolhida enquanto esta carregava
    clipe = a.clipe;
    montar(0);
  };
  const LISTA_MAX = 200;
  const listar = () => {
    const q = $('busca').value.toLowerCase(), achadas = lista.filter(a => a.nome.toLowerCase().includes(q));
    $('clipes').replaceChildren(...achadas.slice(0, LISTA_MAX).map(a => {
      const b = document.createElement('button');
      b.textContent = a.nome;
      b.classList.toggle('ativa', !!clipe && a.clipe === clipe);
      b.onclick = () => tocar(a, b).catch(e => { b.title = e.message; b.disabled = true; });
      return b;
    }));
    if (achadas.length > LISTA_MAX) $('clipes').append(`e mais ${achadas.length - LISTA_MAX}; use o filtro`);
  };
  $('busca').hidden = lista.length < 10;
  $('busca').oninput = listar;
  listar();
  if (g.animations.length) tocar(lista[0], $('clipes').firstChild);

  if (g.pecas?.length > 1) {
    const grupos = Map.groupBy(g.pecas, p => p.grupo);
    for (const [nome, pecas] of grupos) {
      const d = document.createElement('details'), s = document.createElement('summary');
      d.open = pecas.some(p => p.ligada);
      s.textContent = `${nome} (${pecas.length})`;
      d.append(s);
      for (const p of pecas) {
        const l = document.createElement('label'), c = document.createElement('input');
        c.type = 'checkbox'; c.checked = p.ligada;
        c.onchange = async () => {
          const tempo = partes[0]?.acao.time ?? 0;
          if (c.checked) await g.ligar(p).catch(e => { c.checked = false; l.title = e.message; });
          else if (p.objeto) p.objeto.visible = false;
          aplicarArame(); montar(tempo); contar(); mapa.atualizar();
        };
        l.append(c, ' ' + p.nome);
        d.append(l);
      }
      $('pecas').append(d);
    }
  }

  // Com o mapa aberto, um clique (sem arrastar) no modelo mostra a textura daquela parte.
  const mapa = mapaDeTextura(g.scene, $);
  let toque = null;
  tela.domElement.addEventListener('pointerdown', e => { toque = [e.clientX, e.clientY]; });
  tela.domElement.addEventListener('pointerup', e => {
    if ($('mapa').hidden || !toque || Math.hypot(e.clientX - toque[0], e.clientY - toque[1]) > 4) return;
    const q = tela.domElement.getBoundingClientRect(), raioLaser = new THREE.Raycaster();
    raioLaser.setFromCamera(new THREE.Vector2((e.clientX - q.left) / q.width * 2 - 1, 1 - (e.clientY - q.top) / q.height * 2), camera);
    const alvo = raioLaser.intersectObject(g.scene, true).find(i => { for (let o = i.object; o; o = o.parent) if (!o.visible) return false; return i.object.isMesh; });
    if (alvo) mapa.escolherMaterial([alvo.object.material].flat()[alvo.face?.materialIndex ?? 0] ?? alvo.object.material);
  });

  const aplicarArame = () => g.scene.traverse(o => { for (const m of [o.material].flat()) if (m) m.wireframe = $('arame').checked; });
  $('pausa').onclick = () => { pausado = !pausado; $('pausa').textContent = pausado ? 'Tocar' : 'Pausar'; };
  $('tempo').oninput = e => partes.forEach(p => { p.acao.time = +e.target.value; p.mix.update(0); });
  $('vel').onchange = e => { velocidade = +e.target.value; };
  $('grade').onchange = e => { grade.visible = e.target.checked; };
  $('ossos').onchange = e => { ossos.visible = e.target.checked; };
  $('arame').onchange = aplicarArame;

  // Cenário: anda pelo mapa com o teclado; os controles de giro passam a olhar em volta.
  const teclas = new Set();
  $('andar').hidden = !cenario;
  $('entrar').onclick = e => {
    // Começa no centro do mapa, à altura dos olhos.
    camera.position.set(centro.x, caixa.min.y + Math.min(1.7, raio / 4), centro.z);
    camera.near = 0.05; camera.updateProjectionMatrix();
    giro.target.copy(camera.position).add(new THREE.Vector3(0, 0, -0.1));
    giro.enableZoom = giro.enablePan = false; giro.rotateSpeed = -0.4;
    e.target.blur();
  };
  if (cenario) {
    addEventListener('keydown', e => {
      if (e.target.matches('input, select') || e.ctrlKey || e.altKey || e.metaKey) return;
      teclas.add(e.code);
    });
    addEventListener('keyup', e => teclas.delete(e.code));
    addEventListener('blur', () => teclas.clear());
  }
  const frente = new THREE.Vector3(), lado = new THREE.Vector3(), passo = new THREE.Vector3();
  const andar = dt => {
    if (!teclas.size) return;
    const eixo = (a, b) => teclas.has(a) - teclas.has(b);
    camera.getWorldDirection(frente);
    lado.crossVectors(frente, camera.up).normalize();
    passo.set(0, eixo('KeyE', 'KeyQ'), 0).addScaledVector(frente, eixo('KeyW', 'KeyS')).addScaledVector(lado, eixo('KeyD', 'KeyA'));
    passo.multiplyScalar(dt * (teclas.has('ShiftLeft') ? 15 : 4));
    camera.position.add(passo); giro.target.add(passo);
  };

  const relogio = new THREE.Timer();
  tela.setAnimationLoop(t => {
    relogio.update(t);
    const dt = Math.min(relogio.getDelta(), 0.1);
    if (!pausado) partes.forEach(p => p.mix.update(dt * velocidade));
    if (partes.length && !$('tempo').matches(':active')) $('tempo').value = partes[0].acao.time;
    andar(dt);
    giro.update();
    tela.render(cena, camera);
  });
}
