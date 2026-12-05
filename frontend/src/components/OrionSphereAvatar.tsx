import React, { useEffect, useMemo, useRef } from 'react';
import {
  ORION_PATH_LEFT,
  ORION_PATH_RIGHT,
  SpherePoint3D,
  parseOrionSvgToSphere,
} from '../utils/orionVisagePaths';

import { AssistantOrbState, AssistantPersona } from '../types/orion';

export type { AssistantOrbState, AssistantPersona };

interface OrionSphereAvatarProps {
  state: AssistantOrbState;
  persona?: AssistantPersona;
  size?: number;
  className?: string;
}

interface RingSample {
  z: number;
  sx: number;
  sy: number;
}

const RING_SEGMENTS = 120;
const SPHERE_RADIUS_NORM = 0.87;
const RING_RADIUS = 0.94;
const RING_ROLL_DEG = 36;

function projectTumblingRingPoint(
  theta: number,
  radius: number,
  spinAngle: number,
  rollZ: number,
): SpherePoint3D {
  const x0 = radius * Math.cos(theta);
  const y0 = radius * Math.sin(theta);

  // Spin around X-axis: increasing spin moves front (z > 0) DOWNWARD; decreasing moves front UPWARD
  const x1 = x0;
  const y1 = y0 * Math.cos(spinAngle);
  const z1 = y0 * Math.sin(spinAngle);

  // Diagonal tilt around Z (+36 deg for downward left->right, -36 deg for upward left->right)
  const cosR = Math.cos(rollZ);
  const sinR = Math.sin(rollZ);
  const x2 = x1 * cosR - y1 * sinR;
  const y2 = x1 * sinR + y1 * cosR;

  return { x: x2, y: y2, z: z1 };
}

function projectPoint(
  p: SpherePoint3D,
  cx: number,
  cy: number,
  scale: number,
): { sx: number; sy: number; z: number } {
  const persp = 3.2 / (3.2 - p.z * 0.55);
  return {
    sx: cx + p.x * scale * persp,
    sy: cy - p.y * scale * persp,
    z: p.z,
  };
}

function rotateYawPitch(p: SpherePoint3D, yaw: number, pitch: number): SpherePoint3D {
  const cy = Math.cos(yaw);
  const sy = Math.sin(yaw);
  const x1 = p.x * cy + p.z * sy;
  const z1 = -p.x * sy + p.z * cy;

  const cp = Math.cos(pitch);
  const sp = Math.sin(pitch);
  const y2 = p.y * cp - z1 * sp;
  const z2 = p.y * sp + z1 * cp;
  return { x: x1, y: y2, z: z2 };
}

export const OrionSphereAvatar: React.FC<OrionSphereAvatarProps> = ({
  state,
  persona = 'orion',
  size = 124,
  className = '',
}) => {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const stateRef = useRef<AssistantOrbState>(state);
  stateRef.current = state;
  const personaRef = useRef<AssistantPersona>(persona);
  personaRef.current = persona;

  const visagePolys = useMemo(() => {
    return {
      left: parseOrionSvgToSphere(ORION_PATH_LEFT),
      right: parseOrionSvgToSphere(ORION_PATH_RIGHT),
    };
  }, []);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;

    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = Math.round(size * dpr);
    canvas.height = Math.round(size * dpr);

    const reducedMotion =
      typeof window !== 'undefined' &&
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    let rafId = 0;
    let lastTs = performance.now();
    let spinPhase = 0.6;
    let speed = 0.85;
    let stateFlash = 0;
    let prevState = stateRef.current;

    const leftRollZ = (RING_ROLL_DEG * Math.PI) / 180;
    const rightRollZ = (-RING_ROLL_DEG * Math.PI) / 180;

    const renderFrame = (nowTs: number) => {
      const dt = Math.min(0.05, Math.max(0.001, (nowTs - lastTs) / 1000));
      lastTs = nowTs;
      const tSec = nowTs / 1000;
      const curState = stateRef.current;
      const isNoiro = personaRef.current === 'noiro';

      if (curState !== prevState) {
        if (curState === 'success' || curState === 'error') {
          stateFlash = 1.0;
        }
        prevState = curState;
      }
      stateFlash = Math.max(0, stateFlash - dt * 1.1);

      const targetSpeed =
        curState === 'searching'
          ? 2.35
          : curState === 'awaiting_followup'
            ? 1.25
            : 0.85;
      speed += (targetSpeed - speed) * Math.min(1, dt * 6);
      if (!reducedMotion) {
        spinPhase += (isNoiro ? -1 : 1) * speed * dt;
      }

      ctx.save();
      ctx.scale(dpr, dpr);
      ctx.clearRect(0, 0, size, size);

      const cx = size / 2;
      const cy = size / 2;
      const unitScale = size * 0.44;
      const spherePx = SPHERE_RADIUS_NORM * unitScale;

      const isSearching = curState === 'searching';
      const isAwaiting = curState === 'awaiting_followup';
      const isErrorFlash = curState === 'error' && stateFlash > 0.05;
      const isSuccessFlash = curState === 'success' && stateFlash > 0.05;

      const primaryRgb = isNoiro
        ? isErrorFlash
          ? '244, 63, 94'
          : isSearching
            ? '255, 75, 110'
            : '255, 42, 85'
        : isErrorFlash
          ? '244, 63, 94'
          : isSuccessFlash
            ? '16, 185, 129'
            : isSearching
              ? '0, 240, 255'
              : isAwaiting
                ? '56, 189, 248'
                : '89, 212, 230';

      const secondaryRgb = isNoiro ? '190, 18, 60' : isAwaiting ? '245, 158, 11' : primaryRgb;

      // 0. Subtle ambient corona behind the sphere
      const corona = ctx.createRadialGradient(cx, cy, spherePx * 0.45, cx, cy, unitScale * 1.12);
      corona.addColorStop(0, `rgba(${primaryRgb}, ${isSearching ? 0.24 : 0.14})`);
      corona.addColorStop(0.72, isNoiro ? 'rgba(62, 10, 24, 0.14)' : 'rgba(11, 42, 66, 0.12)');
      corona.addColorStop(1, 'rgba(6, 9, 15, 0)');
      ctx.fillStyle = corona;
      ctx.beginPath();
      ctx.arc(cx, cy, unitScale * 1.12, 0, Math.PI * 2);
      ctx.fill();

      const sampleTumblingRing = (radius: number, spinAngle: number, rollZ: number): RingSample[] => {
        const samples: RingSample[] = [];
        for (let i = 0; i < RING_SEGMENTS; i++) {
          const theta = (i / RING_SEGMENTS) * Math.PI * 2;
          const p3 = projectTumblingRingPoint(theta, radius, spinAngle, rollZ);
          const proj = projectPoint(p3, cx, cy, unitScale);
          samples.push({ z: proj.z, sx: proj.sx, sy: proj.sy });
        }
        return samples;
      };

      // Left ring (+36 deg roll): front arc rolls continuously DOWNWARD (+spinPhase)
      // Right ring (-36 deg roll): front arc rolls continuously UPWARD (-spinPhase + pi/2)
      const leftMain = sampleTumblingRing(RING_RADIUS, spinPhase, leftRollZ);
      const leftWake = sampleTumblingRing(RING_RADIUS * 0.985, spinPhase - 0.14, leftRollZ);
      const rightMain = sampleTumblingRing(RING_RADIUS, -spinPhase + Math.PI / 2, rightRollZ);
      const rightWake = sampleTumblingRing(RING_RADIUS * 0.985, -spinPhase + Math.PI / 2 + 0.14, rightRollZ);

      const drawTumblingHalf = (
        samples: RingSample[],
        rgb: string,
        drawBack: boolean,
        isWake: boolean,
      ) => {
        let maxZ = -1;
        let crestSample: RingSample | null = null;

        for (let i = 0; i < RING_SEGMENTS; i++) {
          const a = samples[i];
          const b = samples[(i + 1) % RING_SEGMENTS];
          const zMid = (a.z + b.z) * 0.5;
          const isFrontSeg = zMid > 0;
          if (drawBack && isFrontSeg) continue;
          if (!drawBack && !isFrontSeg) continue;

          const normZ = Math.max(0.0, Math.min(1.0, Math.abs(zMid) / RING_RADIUS));
          if (!drawBack && !isWake && zMid > maxZ) {
            maxZ = zMid;
            crestSample = a;
          }

          const alpha = isWake
            ? drawBack
              ? 0.06
              : 0.14 + 0.18 * normZ
            : drawBack
              ? 0.14 + 0.10 * (1.0 - normZ)
              : 0.42 + 0.54 * normZ;

          const lw =
            (isWake ? 0.9 + 0.4 * normZ : drawBack ? 1.15 : 1.55 + 1.35 * normZ) *
            Math.max(0.75, size / 110);

          ctx.save();
          if (!drawBack && !isWake && normZ > 0.35) {
            ctx.shadowColor = `rgba(${rgb}, 0.85)`;
            ctx.shadowBlur = 5 + normZ * 4;
          }
          ctx.strokeStyle = `rgba(${rgb}, ${Math.min(1, alpha).toFixed(3)})`;
          ctx.lineWidth = lw;
          ctx.lineCap = 'round';
          ctx.beginPath();
          ctx.moveTo(a.sx, a.sy);
          ctx.lineTo(b.sx, b.sy);
          ctx.stroke();
          ctx.restore();
        }

        // Subtle luminous highlight at the front-most crest of each sweeping arc
        if (!drawBack && !isWake && crestSample && maxZ > 0.15) {
          const glowR = Math.max(1.8, (size / 52) * (0.85 + maxZ * 0.35));
          ctx.save();
          ctx.fillStyle = 'rgba(225, 252, 255, 0.92)';
          ctx.shadowColor = `rgba(${rgb}, 0.95)`;
          ctx.shadowBlur = 8;
          ctx.beginPath();
          ctx.arc(crestSample.sx, crestSample.sy, glowR, 0, Math.PI * 2);
          ctx.fill();
          ctx.restore();
        }
      };

      // 1. Back halves of both tumbling diagonal rings (occluded behind the sphere core)
      drawTumblingHalf(leftWake, primaryRgb, true, true);
      drawTumblingHalf(leftMain, primaryRgb, true, false);
      drawTumblingHalf(rightWake, secondaryRgb, true, true);
      drawTumblingHalf(rightMain, secondaryRgb, true, false);

      // 2. Dark obsidian / midnight-navy 3D sphere core
      ctx.save();
      const sphereGrad = ctx.createRadialGradient(
        cx - spherePx * 0.28,
        cy - spherePx * 0.28,
        spherePx * 0.08,
        cx,
        cy,
        spherePx,
      );
      sphereGrad.addColorStop(0, isNoiro ? '#4f0d20' : '#114e75');
      sphereGrad.addColorStop(0.45, isNoiro ? '#2d0713' : '#0c314d');
      sphereGrad.addColorStop(0.84, isNoiro ? '#140308' : '#071729');
      sphereGrad.addColorStop(1, isNoiro ? '#070104' : '#040b14');

      ctx.fillStyle = sphereGrad;
      ctx.beginPath();
      ctx.arc(cx, cy, spherePx, 0, Math.PI * 2);
      ctx.fill();

      // Subtle Fresnel sphere rim
      ctx.strokeStyle = `rgba(${primaryRgb}, ${isSearching ? 0.62 : 0.38})`;
      ctx.lineWidth = Math.max(1.1, size * 0.013);
      ctx.stroke();

      // Clip interior visage to sphere face
      ctx.beginPath();
      ctx.arc(cx, cy, spherePx * 0.985, 0, Math.PI * 2);
      ctx.clip();

      // 3. Hemispherically projected Orion visage contours
      const breath = reducedMotion ? 1.0 : 1.0 + 0.015 * Math.sin(1.6 * tSec);
      const yaw = reducedMotion ? 0 : 0.08 * Math.sin(0.75 * tSec);
      const pitch = reducedMotion ? 0 : 0.05 * Math.cos(0.55 * tSec);
      const visageScale = spherePx * 0.92 * breath;

      const traceProjectedPoly = (poly: SpherePoint3D[]) => {
        if (poly.length === 0) return;
        ctx.beginPath();
        for (let i = 0; i < poly.length; i++) {
          const rot = rotateYawPitch(poly[i], yaw, pitch);
          const proj = projectPoint(rot, cx, cy, visageScale);
          if (i === 0) ctx.moveTo(proj.sx, proj.sy);
          else ctx.lineTo(proj.sx, proj.sy);
        }
        ctx.closePath();
      };

      ctx.shadowColor = `rgba(${primaryRgb}, ${isSearching ? 0.95 : 0.7})`;
      ctx.shadowBlur = Math.max(4, size * 0.055);
      ctx.fillStyle = `rgba(${primaryRgb}, ${isSearching ? 0.34 : 0.24})`;
      ctx.strokeStyle = `rgba(${primaryRgb}, 0.95)`;
      ctx.lineWidth = Math.max(1.1, size * 0.014);

      for (const poly of [visagePolys.left, visagePolys.right]) {
        traceProjectedPoly(poly);
        ctx.fill();
        ctx.stroke();
      }

      // Searching state scanline across the visage
      if (isSearching && !reducedMotion) {
        const scanNorm = ((tSec * 0.9) % 1.4) - 0.7;
        const scanY = cy - scanNorm * spherePx;
        const scanGrad = ctx.createLinearGradient(0, scanY - 8, 0, scanY + 8);
        scanGrad.addColorStop(0, isNoiro ? 'rgba(255, 42, 85, 0)' : 'rgba(0, 240, 255, 0)');
        scanGrad.addColorStop(0.5, isNoiro ? 'rgba(255, 190, 205, 0.55)' : 'rgba(200, 255, 255, 0.55)');
        scanGrad.addColorStop(1, isNoiro ? 'rgba(255, 42, 85, 0)' : 'rgba(0, 240, 255, 0)');
        ctx.fillStyle = scanGrad;
        ctx.fillRect(cx - spherePx, scanY - 8, spherePx * 2, 16);
      }

      ctx.restore();

      // 4. Front halves of both tumbling diagonal rings (sweeping downward & upward across the sphere)
      drawTumblingHalf(leftWake, primaryRgb, false, true);
      drawTumblingHalf(leftMain, primaryRgb, false, false);
      drawTumblingHalf(rightWake, secondaryRgb, false, true);
      drawTumblingHalf(rightMain, secondaryRgb, false, false);

      ctx.restore();

      if (!reducedMotion && !document.hidden) {
        rafId = requestAnimationFrame(renderFrame);
      }
    };

    const handleVisibility = () => {
      if (!document.hidden && !reducedMotion) {
        cancelAnimationFrame(rafId);
        lastTs = performance.now();
        rafId = requestAnimationFrame(renderFrame);
      }
    };

    document.addEventListener('visibilitychange', handleVisibility);
    rafId = requestAnimationFrame(renderFrame);

    return () => {
      cancelAnimationFrame(rafId);
      document.removeEventListener('visibilitychange', handleVisibility);
    };
  }, [size, visagePolys]);

  return (
    <div
      className={`relative flex items-center justify-center flex-shrink-0 select-none ${className}`}
      style={{ width: size, height: size }}
      aria-label={`${persona === 'noiro' ? 'Noiro' : 'Orion'} spherical avatar (${state})`}
    >
      <canvas
        ref={canvasRef}
        style={{ width: size, height: size }}
        className="block"
      />
    </div>
  );
};
