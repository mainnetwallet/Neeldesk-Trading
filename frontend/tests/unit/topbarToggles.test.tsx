import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { TopBar } from '../../src/components/TopBar';
import type { BookState } from '../../src/types';

const book = (name: 'PAPER' | 'LIVE', enabled: boolean): BookState => ({
  book: name,
  enabled,
  equity: '100',
  cash: '100',
  unrealized: '0',
  realized_today: '0',
  day_pnl: '0',
  drawdown_pct: 0,
  peak_equity: '100',
  fees_paid: '0',
  funding_paid: '0',
  margin_used: '0',
  open_positions: 0,
});

function setup(paperOn: boolean, liveOn = false, activeBook: 'PAPER' | 'LIVE' = 'PAPER', paperLoaded = true) {
  const onRequestToggleBook = vi.fn();
  render(
    <TopBar
      status={null}
      activeBook={activeBook}
      paperBook={paperLoaded ? book('PAPER', paperOn) : null}
      liveBook={book('LIVE', liveOn)}
      liveAllowed
      liveBlockReason={null}
      socketStatus="open"
      liveOn={liveOn}
      onSelectBook={vi.fn()}
      onRequestToggleBook={onRequestToggleBook}
      onKillSwitch={vi.fn()}
      killSwitchBusy={false}
      theme="dark"
      onToggleTheme={vi.fn()}
      onLogout={vi.fn()}
      onOpenSettings={vi.fn()}
      criticalAlerts={0}
    />,
  );
  return onRequestToggleBook;
}

describe('TopBar single start/stop switch', () => {
  it('stops PAPER when PAPER is selected and on', () => {
    const toggle = setup(true);
    expect(screen.queryByTestId('toggle-paper')).toBeNull();
    expect(screen.getByTestId('toggle-book').textContent).toContain('Stop PAPER');
    fireEvent.click(screen.getByTestId('toggle-book'));
    expect(toggle).toHaveBeenCalledWith('PAPER', false);
  });

  it('starts PAPER when it is off', () => {
    const toggle = setup(false);
    expect(screen.getByTestId('toggle-book').textContent).toContain('Start PAPER');
    fireEvent.click(screen.getByTestId('toggle-book'));
    expect(toggle).toHaveBeenCalledWith('PAPER', true);
  });

  it('drives LIVE when LIVE is selected', () => {
    const toggle = setup(true, false, 'LIVE');
    expect(screen.getByTestId('toggle-book').textContent).toContain('Start LIVE');
    fireEvent.click(screen.getByTestId('toggle-book'));
    expect(toggle).toHaveBeenCalledWith('LIVE', true);
  });

  it('does not offer "Start PAPER" before the book state has loaded', () => {
    const toggle = setup(false, false, 'PAPER', false);
    const button = screen.getByTestId('toggle-book') as HTMLButtonElement;
    expect(button.textContent).not.toContain('Start');
    expect(button.disabled).toBe(true);
    fireEvent.click(button);
    expect(toggle).not.toHaveBeenCalled();
  });
});
