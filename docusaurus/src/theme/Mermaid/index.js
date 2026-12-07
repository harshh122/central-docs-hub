/**
 * Wraps Docusaurus' built-in <Mermaid> component (swizzle "wrap"), so it applies to EVERY ```mermaid diagram
 * automatically. It adds three things:
 *
 *  1. The ELK layout engine is registered before the first diagram is drawn (cleaner arrow routing).
 *  2. An "Enlarge" button on each diagram. It opens a full-screen viewer with pan and zoom:
 *       - mouse wheel / pinch / + and - buttons to zoom, drag to pan
 *       - "Fit" (or key 0) to fit the diagram on screen, Escape or the X button to close
 *  3. A readable minimum size: a wide diagram scrolls sideways instead of shrinking until its text is unreadable.
 *  4. Long labels are broken into short lines before the diagram is drawn, so a box is sized to its wrapped text and
 *     the text is never cut off at the box edge (see wrapDiagramLabels). Diagram sources are not edited on disk.
 *
 * It only reads the SVG that Docusaurus has already rendered, so it does not depend on Mermaid internals.
 */
import React, {useCallback, useEffect, useMemo, useRef, useState} from 'react';
import {createPortal} from 'react-dom';
import Mermaid from '@theme-original/Mermaid';

import './styles.css';

// ---------------------------------------------------------------------------------------------------------------
// ELK layout engine: registered once, before the first diagram renders. If it cannot be loaded, diagrams still draw
// with Mermaid's default layout.
// ---------------------------------------------------------------------------------------------------------------
let elkPromise = null;
function ensureElkLayout() {
  if (!elkPromise) {
    elkPromise = Promise.all([import('mermaid'), import('@mermaid-js/layout-elk')])
      .then(async ([mermaidModule, elkModule]) => {
        const mermaid = mermaidModule.default ?? mermaidModule;
        mermaid.registerLayoutLoaders(elkModule.default ?? elkModule);
        // Mermaid measures every label to size its box: wait for the page fonts first, or the boxes are sized for
        // a fallback font and the final text is wider than its box.
        try {
          if (typeof document !== 'undefined' && document.fonts && document.fonts.ready) {
            await document.fonts.ready;
          }
        } catch (error) {
          /* measuring with the fallback font is still better than not drawing */
        }
        return true;
      })
      .catch((error) => {
        // eslint-disable-next-line no-console
        console.warn('[docs] ELK diagram layout is not available, using the default layout.', error);
        return false;
      });
  }
  return elkPromise;
}

const MIN_SCALE = 0.15;
const MAX_SCALE = 8;
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));

function naturalSize(svg) {
  const vb = svg.viewBox && svg.viewBox.baseVal;
  if (vb && vb.width && vb.height) {
    return {w: vb.width, h: vb.height};
  }
  const rect = svg.getBoundingClientRect();
  return {w: rect.width || 800, h: rect.height || 600};
}


// ---------------------------------------------------------------------------------------------------------------
// Label wrapping
// ---------------------------------------------------------------------------------------------------------------
// Mermaid's own wrapping did not take effect with the ELK layout: long labels stayed on one line and were cut at the
// box edge. So long labels get explicit <br/> line breaks before the source reaches Mermaid.
const NODE_WIDTH = 24; // characters per line in a box
const EDGE_WIDTH = 22; // characters per line on an arrow label
const TITLE_WIDTH = 30; // characters per line in a group (subgraph) title

// pieces of one long token: after / - _ . and before a capital that follows a lowercase letter or digit
function splitToken(token) {
  return token
    .replace(/([/\-_.])(?=[^\s/\-_.])/g, '$1\u0000')
    .replace(/([a-z0-9])(?=[A-Z])/g, '$1\u0000')
    .split('\u0000');
}

function wrapLabel(text, width) {
  if (!text) return text;
  // a label that already has line breaks: wrap each of its lines on its own
  if (/<br\s*\/?>/i.test(text)) {
    return text
      .split(/<br\s*\/?>/i)
      .map((part) => wrapLabel(part, width))
      .join('<br/>');
  }
  if (text.length <= width || /^\s*<.*>\s*$/.test(text)) return text;
  const lines = [];
  let line = '';
  const push = (piece, sep) => {
    if (line && (line + sep + piece).length > width) {
      lines.push(line);
      line = piece;
    } else {
      line = line ? line + sep + piece : piece;
    }
  };
  for (const word of text.split(/\s+/).filter(Boolean)) {
    if (word.length <= width || /#\w+;/.test(word)) {
      push(word, ' ');
      continue;
    }
    // a long name without spaces: break it at word boundaries inside the name
    let first = true;
    for (const part of splitToken(word)) {
      push(part, first ? ' ' : '');
      first = false;
    }
  }
  if (line) lines.push(line);
  return lines.join('<br/>');
}

/**
 * Break long labels of a flowchart into short lines (node labels, arrow labels, group titles). Other diagram types and
 * the %%{init}%% line are left alone. Only the text inside labels changes, never the structure of the diagram.
 */
function wrapDiagramLabels(source) {
  if (typeof source !== 'string') return source;
  const body = source.replace(/^\s*(?:%%[^\n]*\n\s*)*/, '');
  if (!/^(flowchart|graph)\b/.test(body)) return source;
  return source
    .split('\n')
    .map((line) => {
      const t = line.trim();
      if (t.startsWith('%%') || /^(classDef|class|style|linkStyle|click|direction)\b/.test(t)) return line;
      const isSubgraph = /^subgraph\b/.test(t);
      let out = line.replace(/"([^"\n]*)"/g, (m, text, offset, whole) => {
        const before = whole.slice(0, offset).trimEnd();
        const width = isSubgraph ? TITLE_WIDTH : before.endsWith('|') ? EDGE_WIDTH : NODE_WIDTH;
        return `"${wrapLabel(text, width)}"`;
      });
      // arrow labels written without quotes:  A -->|text| B
      out = out.replace(/\|([^|"\n]+)\|/g, (m, text) => `|${wrapLabel(text, EDGE_WIDTH)}|`);
      // box labels written without quotes:  A[text]  (not the [[ ]] / [( )] shapes)
      out = out.replace(/(\w)\[([^\[\]"\n()]+)\]/g, (m, id, text) => `${id}[${wrapLabel(text, NODE_WIDTH)}]`);
      return out;
    })
    .join('\n');
}

// ---------------------------------------------------------------------------------------------------------------
// Full-screen viewer
// ---------------------------------------------------------------------------------------------------------------
function DiagramViewer({snapshot, onClose}) {
  const stageRef = useRef(null);
  const closeRef = useRef(null);
  const pointers = useRef(new Map());
  const gesture = useRef({startDist: 0, startScale: 1});
  const [view, setView] = useState({scale: 1, x: 0, y: 0});
  const viewRef = useRef(view);
  viewRef.current = view;

  const fit = useCallback(() => {
    const stage = stageRef.current;
    if (!stage) return;
    const {width, height} = stage.getBoundingClientRect();
    // small diagrams are shown larger than life (up to 1.8x) so their text is comfortable to read
    const scale = clamp(Math.min((width * 0.94) / snapshot.w, (height * 0.92) / snapshot.h), MIN_SCALE, 1.8);
    setView({scale, x: (width - snapshot.w * scale) / 2, y: (height - snapshot.h * scale) / 2});
  }, [snapshot]);

  const zoomAt = useCallback((factor, cx, cy) => {
    setView((v) => {
      const scale = clamp(v.scale * factor, MIN_SCALE, MAX_SCALE);
      const k = scale / v.scale;
      return {scale, x: cx - (cx - v.x) * k, y: cy - (cy - v.y) * k};
    });
  }, []);

  const zoomCentre = useCallback((factor) => {
    const stage = stageRef.current;
    if (!stage) return;
    const r = stage.getBoundingClientRect();
    zoomAt(factor, r.width / 2, r.height / 2);
  }, [zoomAt]);

  // open: fit, lock page scroll, focus the close button; close: give the page its scroll back
  useEffect(() => {
    fit();
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    closeRef.current?.focus();
    const onResize = () => fit();
    window.addEventListener('resize', onResize);
    return () => {
      document.body.style.overflow = previousOverflow;
      window.removeEventListener('resize', onResize);
    };
  }, [fit]);

  // keyboard
  useEffect(() => {
    const onKey = (event) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        onClose();
      } else if (event.key === '+' || event.key === '=') {
        zoomCentre(1.25);
      } else if (event.key === '-' || event.key === '_') {
        zoomCentre(0.8);
      } else if (event.key === '0') {
        fit();
      }
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [onClose, zoomCentre, fit]);

  // wheel zoom needs a non-passive listener so the page behind does not scroll
  useEffect(() => {
    const stage = stageRef.current;
    if (!stage) return undefined;
    const onWheel = (event) => {
      event.preventDefault();
      const rect = stage.getBoundingClientRect();
      zoomAt(Math.exp(-event.deltaY * 0.0015), event.clientX - rect.left, event.clientY - rect.top);
    };
    stage.addEventListener('wheel', onWheel, {passive: false});
    return () => stage.removeEventListener('wheel', onWheel);
  }, [zoomAt]);

  // drag to pan, two fingers to pinch
  const onPointerDown = (event) => {
    stageRef.current?.setPointerCapture(event.pointerId);
    pointers.current.set(event.pointerId, {x: event.clientX, y: event.clientY});
    if (pointers.current.size === 2) {
      const [a, b] = [...pointers.current.values()];
      gesture.current = {startDist: Math.hypot(a.x - b.x, a.y - b.y) || 1, startScale: viewRef.current.scale};
    }
  };
  const onPointerMove = (event) => {
    const prev = pointers.current.get(event.pointerId);
    if (!prev) return;
    const next = {x: event.clientX, y: event.clientY};
    pointers.current.set(event.pointerId, next);
    if (pointers.current.size === 1) {
      setView((v) => ({...v, x: v.x + next.x - prev.x, y: v.y + next.y - prev.y}));
    } else if (pointers.current.size === 2) {
      const [a, b] = [...pointers.current.values()];
      const dist = Math.hypot(a.x - b.x, a.y - b.y) || 1;
      const rect = stageRef.current.getBoundingClientRect();
      const target = clamp(gesture.current.startScale * (dist / gesture.current.startDist), MIN_SCALE, MAX_SCALE);
      zoomAt(target / viewRef.current.scale, (a.x + b.x) / 2 - rect.left, (a.y + b.y) / 2 - rect.top);
    }
  };
  const onPointerUp = (event) => {
    pointers.current.delete(event.pointerId);
  };

  return (
    <div
      className="gc-viewer"
      role="dialog"
      aria-modal="true"
      aria-label="Diagram viewer"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}>
      <div className="gc-viewer__bar">
        <span className="gc-viewer__hint">Scroll to zoom · drag to move · Esc to close</span>
        <div className="gc-viewer__buttons">
          <button type="button" onClick={() => zoomCentre(0.8)} aria-label="Zoom out" title="Zoom out (-)">−</button>
          <span className="gc-viewer__zoom" aria-live="polite">{Math.round(view.scale * 100)}%</span>
          <button type="button" onClick={() => zoomCentre(1.25)} aria-label="Zoom in" title="Zoom in (+)">+</button>
          <button type="button" onClick={fit} title="Fit to screen (0)">Fit</button>
          <button type="button" ref={closeRef} onClick={onClose} aria-label="Close" title="Close (Esc)">✕</button>
        </div>
      </div>
      <div
        ref={stageRef}
        className="gc-viewer__stage"
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={onPointerUp}
        onPointerCancel={onPointerUp}
        onDoubleClick={fit}>
        <div
          className="gc-viewer__canvas"
          style={{width: snapshot.w, height: snapshot.h, transform: `translate(${view.x}px, ${view.y}px) scale(${view.scale})`}}
          // the markup is the SVG Mermaid already rendered on this page
          dangerouslySetInnerHTML={{__html: snapshot.html}}
        />
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------------------------------------------
// The wrapper every diagram goes through
// ---------------------------------------------------------------------------------------------------------------
export default function MermaidWithViewer(props) {
  const hostRef = useRef(null);
  const buttonRef = useRef(null);
  const [engineReady, setEngineReady] = useState(false);
  const [hasSvg, setHasSvg] = useState(false);
  const [snapshot, setSnapshot] = useState(null);
  // long labels get line breaks so no box is narrower than its text
  const wrappedValue = useMemo(() => wrapDiagramLabels(props.value), [props.value]);

  useEffect(() => {
    let alive = true;
    ensureElkLayout().then(() => alive && setEngineReady(true));
    return () => {
      alive = false;
    };
  }, []);

  // note when the SVG exists and keep wide diagrams from shrinking below 75% of their natural size
  useEffect(() => {
    const host = hostRef.current;
    if (!host) return undefined;
    const sync = () => {
      const svg = host.querySelector('svg');
      setHasSvg(Boolean(svg));
      if (svg) {
        svg.style.minWidth = `${Math.round(naturalSize(svg).w * 0.75)}px`;
      }
    };
    sync();
    const observer = new MutationObserver(sync);
    observer.observe(host, {childList: true, subtree: true});
    return () => observer.disconnect();
  }, [engineReady, props.value]);

  const open = () => {
    const svg = hostRef.current?.querySelector('svg');
    if (!svg) return;
    const {w, h} = naturalSize(svg);
    const clone = svg.cloneNode(true);
    clone.removeAttribute('style');
    clone.setAttribute('width', String(w));
    clone.setAttribute('height', String(h));
    clone.style.maxWidth = 'none';
    setSnapshot({html: clone.outerHTML, w, h});
  };

  const close = useCallback(() => {
    setSnapshot(null);
    buttonRef.current?.focus();
  }, []);

  return (
    <div className="gc-mermaid">
      <div ref={hostRef} className="gc-mermaid__host">
        {engineReady ? <Mermaid {...props} value={wrappedValue} /> : <div className="gc-mermaid__loading">Loading diagram…</div>}
      </div>
      {hasSvg && (
        <button
          ref={buttonRef}
          type="button"
          className="gc-mermaid__enlarge"
          onClick={open}
          aria-label="Enlarge diagram"
          title="Enlarge diagram (zoom and pan)">
          <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true" focusable="false">
            <path
              d="M4 10V4h6M20 10V4h-6M4 14v6h6M20 14v6h-6"
              fill="none"
              stroke="currentColor"
              strokeWidth="2"
              strokeLinecap="round"
              strokeLinejoin="round"
            />
          </svg>
          <span>Enlarge</span>
        </button>
      )}
      {snapshot && typeof document !== 'undefined' && createPortal(<DiagramViewer snapshot={snapshot} onClose={close} />, document.body)}
    </div>
  );
}
