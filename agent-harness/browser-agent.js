(() => {
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const codes = {
    w: 'KeyW', a: 'KeyA', s: 'KeyS', d: 'KeyD', i: 'KeyI', z: 'KeyZ',
    ' ': 'Space', '1': 'Digit1', '2': 'Digit2', '3': 'Digit3', '4': 'Digit4',
  };
  const events = [];

  function emit(type, detail = {}) {
    const event = { type, at: Date.now(), ...detail };
    events.push(event);
    if (events.length > 100) events.shift();
    window.dispatchEvent(new CustomEvent('m2agent', { detail: event }));
    return event;
  }

  function keyboard(type, key) {
    const init = {
      key,
      code: codes[key.toLowerCase?.() ?? key] ?? key,
      bubbles: true,
      cancelable: true,
      composed: true,
    };
    document.dispatchEvent(new KeyboardEvent(type, init));
  }

  async function hold(key, milliseconds) {
    emit('key-hold', { key, milliseconds });
    keyboard('keydown', key);
    try {
      await sleep(milliseconds);
    } finally {
      keyboard('keyup', key);
    }
  }

  async function press(key, milliseconds = 80) {
    await hold(key, milliseconds);
  }

  async function click(x, y, count = 1) {
    const target = document.elementFromPoint(x, y) ?? Module?.canvas ?? document.body;
    emit('click', { x, y, count });
    for (let i = 0; i < count; i += 1) {
      const init = { clientX: x, clientY: y, bubbles: true, cancelable: true, button: 0 };
      target.dispatchEvent(new PointerEvent('pointerdown', init));
      target.dispatchEvent(new MouseEvent('mousedown', init));
      target.dispatchEvent(new PointerEvent('pointerup', init));
      target.dispatchEvent(new MouseEvent('mouseup', init));
      target.dispatchEvent(new MouseEvent('click', init));
      if (i + 1 < count) await sleep(100);
    }
  }

  async function combatPulse({ forwardMs = 700, attackMs = 1200, pickup = true } = {}) {
    emit('combat-pulse', { forwardMs, attackMs, pickup });
    await hold('w', forwardMs);
    await hold(' ', attackMs);
    if (pickup) await press('z');
  }

  async function combatLoop({ cycles = 10, potionEvery = 4 } = {}) {
    emit('combat-loop-start', { cycles, potionEvery });
    for (let i = 0; i < cycles; i += 1) {
      await combatPulse();
      if (potionEvery > 0 && (i + 1) % potionEvery === 0) await press('1');
      await sleep(250);
    }
    emit('combat-loop-done', { cycles });
  }

  globalThis.m2Agent = Object.freeze({
    version: 1,
    sleep,
    hold,
    press,
    click,
    combatPulse,
    combatLoop,
    events: () => events.slice(),
    playerName: () => globalThis.__m2PlayerName ?? null,
  });
  emit('ready', { version: 1 });
})();
