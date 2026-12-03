import React from 'react';
import { ORION_PATH_LEFT, ORION_PATH_RIGHT } from '../utils/orionVisagePaths';

interface OrionLogoProps {
  className?: string;
  size?: number;
}

export const OrionLogo: React.FC<OrionLogoProps> = ({ className = '', size = 28 }) => {
  return (
    <div
      className={`relative flex items-center justify-center flex-shrink-0 select-none ${className}`}
      style={{ width: size, height: size }}
    >
      <svg
        viewBox="0 0 100 140"
        fill="none"
        xmlns="http://www.w3.org/2000/svg"
        className="w-full h-full drop-shadow-[0_0_8px_rgba(89,212,230,0.65)]"
        preserveAspectRatio="xMidYMid meet"
      >
        <defs>
          <filter id="orionVisageGlow" x="-30%" y="-30%" width="160%" height="160%">
            <feGaussianBlur stdDeviation="2.5" result="blur" />
            <feMerge>
              <feMergeNode in="blur" />
              <feMergeNode in="SourceGraphic" />
            </feMerge>
          </filter>
        </defs>

        {/* Ambient Subtle Radial Glow */}
        <circle cx="50" cy="70" r="45" fill="#06B6D4" fillOpacity="0.12" />

        {/* Cybernetic ORION Visage from Waybar Applet */}
        <g filter="url(#orionVisageGlow)">
          <path d={ORION_PATH_LEFT} fill="#59D4E6" />
          <path d={ORION_PATH_RIGHT} fill="#59D4E6" />
        </g>
      </svg>
    </div>
  );
};
