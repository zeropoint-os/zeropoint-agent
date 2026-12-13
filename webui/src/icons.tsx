/**
 * Inline SVG icons for the inspector + actions.
 *
 * All icons use `currentColor` so they pick up the theme's text color
 * automatically. Sizing is via CSS / inline `width|height` props.
 *
 * Style: 1.5px stroke, rounded line caps/joins, no fill. Matches the
 * Metro aesthetic — thin, geometric, restrained.
 */

import type { JSX } from 'preact';

type SvgProps = JSX.SVGAttributes<SVGSVGElement>;

export const CLOSE_ICON_PATH = (
    'M84.02,15.98C74.93,6.89,62.86,1.89,50,1.89s-24.93,5-34.02,14.09'
    + 'S1.89,37.14,1.89,50s5,24.93,14.09,34.02S37.14,98.11,50,98.11'
    + 's24.93-5,34.02-14.09S98.11,62.86,98.11,50S93.11,25.07,84.02,15.98z'
    + ' M80.15,80.15C72.09,88.21,61.38,92.64,50,92.64'
    + 's-22.09-4.43-30.15-12.49c-16.62-16.62-16.62-43.67,0-60.3'
    + 'C27.91,11.79,38.62,7.36,50,7.36s22.09,4.43,30.15,12.49'
    + 'C96.77,36.47,96.77,63.53,80.15,80.15z'
    + ' M71.2,32.67L53.87,50l17.29,17.33c1.07,1.07,1.07,2.79,0,3.87'
    + 'c-.53,.55-1.21,.81-1.92,.81-.69,0-1.4-.28-1.92-.81L49.98,53.87'
    + ' 32.65,71.2c-.53,.55-1.24,.81-1.92,.81s-1.4-.28-1.92-.81'
    + 'c-1.07-1.07-1.07-2.79,0-3.87L46.13,50,28.8,32.67'
    + 'c-1.07-1.07-1.07-2.79,0-3.87,1.07-1.07,2.79-1.07,3.87,0'
    + 'L50,46.13,67.33,28.8c1.07-1.07,2.79-1.07,3.87,0'
    + 'C72.27,29.87,72.27,31.59,71.2,32.67z'
);

const common = {
    width: 16,
    height: 16,
    viewBox: '0 0 24 24',
    fill: 'none',
    stroke: 'currentColor',
    'stroke-width': 1.5,
    'stroke-linecap': 'round' as const,
    'stroke-linejoin': 'round' as const,
};

/** A chain-link icon — "this value is linked to another node." */
export function LinkIcon(props: SvgProps) {
    return (
        <svg {...common} {...props}>
            <path d="M10 14a3 3 0 0 0 4 0l3-3a3 3 0 0 0-4-4l-1 1" />
            <path d="M14 10a3 3 0 0 0-4 0l-3 3a3 3 0 0 0 4 4l1-1" />
        </svg>
    );
}

/** A broken-chain icon — "break this link." */
export function UnlinkIcon(props: SvgProps) {
    return (
        <svg {...common} {...props}>
            <path d="M10 14a3 3 0 0 0 4 0l1-1" />
            <path d="M14 10a3 3 0 0 0-4 0l-1 1" />
            <path d="M17 7l4-4" />
            <path d="M7 17l-4 4" />
        </svg>
    );
}

/** Circular close glyph supplied for compact tile actions. */
export function CloseIcon(props: SvgProps) {
    return (
        <svg
            width={16}
            height={16}
            viewBox="0 0 100 100"
            fill="currentColor"
            aria-hidden="true"
            {...props}
        >
            <path d={CLOSE_ICON_PATH} />
        </svg>
    );
}

export function MoveUpIcon(props: SvgProps) {
    return (
        <svg {...common} {...props}>
            <path d="M5 15l7-7 7 7" />
        </svg>
    );
}

export function MoveDownIcon(props: SvgProps) {
    return (
        <svg {...common} {...props}>
            <path d="M5 9l7 7 7-7" />
        </svg>
    );
}
