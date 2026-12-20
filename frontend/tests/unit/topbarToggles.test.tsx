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

function setup(paperOn: boolean, liveOn = false) {
  const onRequestToggleBook = vi.fn();
  render(
    <TopBar
      status={null}
      activeBook="PAPER"
      paperBook={book('PAPER', paperOn)}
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

describe('TopBar start/stop', () => {
  it('stops PAPER when it is on', () => {
    const toggle = setup(true);
    fireEvent.click(screen.getByTestId('toggle-paper'));
    expect(toggle).toHaveBeenCalledWith('PAPER', false);
    expect(screen.getByTestId('toggle-paper').textContent).toContain('Stop PAPER');
  });

  it('starts PAPER when it is off, and LIVE through its own switch', () => {
    const toggle = setup(false);
    fireEvent.click(screen.getByTestId('toggle-paper'));
    expect(toggle).toHaveBeenCalledWith('PAPER', true);
    fireEvent.click(screen.getByTestId('toggle-live'));
    expect(toggle).toHaveBeenCalledWith('LIVE', true);
    expect(screen.getByTestId('toggle-live').textContent).toContain('Start LIVE');
  });
});
