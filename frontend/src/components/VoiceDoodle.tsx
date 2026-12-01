import React from 'react'

// ─── 语音页手绘涂鸦 ────────────────────────────────────
// 纯 SVG 手绘线条：笔触带走样、粗细不均，靠 stroke-dashoffset 做"一笔一笔画出来"。
// 颜色全部走 currentColor，明暗主题自动跟随。

/** 欢迎页：话筒 + 声波 + 手写下划线，逐笔绘出 */
export const WelcomeDoodle: React.FC = () => (
    <svg
        className="hd-doodle"
        viewBox="0 0 168 132"
        width="168"
        height="132"
        fill="none"
        aria-hidden="true"
    >
        <g stroke="currentColor" strokeWidth="2.3" strokeLinecap="round" strokeLinejoin="round">
            {/* 话筒头（略带歪斜的胶囊） */}
            <path className="hd-line hd-d1" d="M84 20c-8.5-.3-13.2 6.1-13.1 13.9l.2 17.4c.1 8.4 5.6 14.6 13.2 14.7 7.7.1 13-5.9 12.9-14.4l-.2-17.8C97 26.1 92.4 20.3 84 20z" />
            {/* 托架 */}
            <path className="hd-line hd-d2" d="M60.5 48.5c.9 15.2 10.4 24.8 23.7 24.9 13.2.1 22.6-9.2 23.4-24.6" />
            {/* 立杆 */}
            <path className="hd-line hd-d3" d="M84.2 74.2c-.2 6.4-.3 12.4-.4 18.3" />
            {/* 底座（画得有点歪） */}
            <path className="hd-line hd-d4" d="M70 95.4c9.1 2.3 18.3 2.2 27.6-.5" />
            {/* 左声波 */}
            <path className="hd-line hd-d5" d="M51.4 39.6c-6.2 7.1-6.4 21.5-.4 28.6" />
            <path className="hd-line hd-d6" d="M41.6 32.2c-9.6 10.9-9.9 32.9-.6 43.6" />
            {/* 右声波 */}
            <path className="hd-line hd-d7" d="M116.8 39.4c6.3 7 6.6 21.4.7 28.6" />
            <path className="hd-line hd-d8" d="M126.7 31.9c9.7 10.8 10.1 32.8.9 43.6" />
        </g>
    </svg>
)

/** 麦克风按钮外圈的声波弧线：未激活时淡出，说话/播放时逐圈荡开 */
export const MicDoodle: React.FC<{ active?: boolean }> = ({ active = false }) => (
    <svg
        className={`hd-mic-doodle${active ? ' active' : ''}`}
        viewBox="0 0 120 120"
        width="120"
        height="120"
        fill="none"
        aria-hidden="true"
    >
        <g stroke="currentColor" strokeWidth="2" strokeLinecap="round" fill="none">
            <path className="hd-mic-arc arc1" d="M60 22c-11.4.4-20.9 6.7-20.6 18.6" />
            <path className="hd-mic-arc arc2" d="M98 60c.5-11.6-6.4-21.2-18.5-20.8" />
            <path className="hd-mic-arc arc3" d="M60 98c11.5-.4 21-6.8 20.7-18.7" />
            <path className="hd-mic-arc arc4" d="M22 60c-.5 11.6 6.4 21.2 18.6 20.8" />
        </g>
    </svg>
)
