/* global window, document */
(function (global) {
  'use strict';

  const SPEC = global.SIEGE_SPEC;
  const { PALETTE, ENEMY_TYPE, FORMATION, TUNING } = SPEC;

  function clamp(v, lo, hi) {
    return v < lo ? lo : v > hi ? hi : v;
  }

  /**
   * Rich 2.5D Parallax Medieval Woodblock + Dynamic Torch Fog-of-War Renderer
   * - 3 parallax planes (burning gothic skyline / medieval battlements & viaduct / cobblestone road)
   * - Dynamic offscreen fog-of-war mask carved cleanly by aimed torch cone & roaring ram brazier
   * - Katana-ZERO impact juice: curved blade arcs, 4-point weapon glints, hit-invert flash, sparks, afterimages
   * - Zero intrusive text popups during combat — pure visual action readability!
   */
  function createSiegeRenderer(canvas) {
    const ctx = canvas.getContext('2d');
    let width = 1280;
    let height = 720;
    let dpr = 1;

    // Offscreen coarse Xuan-paper grain texture (static, cached once)
    const paperCanvas = document.createElement('canvas');
    paperCanvas.width = 512;
    paperCanvas.height = 512;
    buildPaperTexture(paperCanvas);

    // Offscreen dynamic darkness / torch fog-of-war mask
    const fogCanvas = document.createElement('canvas');
    const fogCtx = fogCanvas.getContext('2d');

    // Ambient catapult fireballs in distant background sky
    const bgFireballs = [
      { x: 0.25, t: 0.1, dur: 5.2 },
      { x: 0.72, t: 2.6, dur: 6.4 }
    ];

    function buildPaperTexture(c) {
      const pctx = c.getContext('2d');
      pctx.fillStyle = PALETTE.paper;
      pctx.fillRect(0, 0, c.width, c.height);
      let s = 48271;
      function rand() {
        s = (s * 16807) % 2147483647;
        return (s - 1) / 2147483646;
      }
      for (let i = 0; i < 80; i++) {
        pctx.fillStyle = rand() > 0.5 ? 'rgba(188,174,146,0.18)' : 'rgba(247,240,223,0.22)';
        pctx.beginPath();
        pctx.arc(rand() * c.width, rand() * c.height, 22 + rand() * 68, 0, Math.PI * 2);
        pctx.fill();
      }
      pctx.lineWidth = 0.85;
      for (let i = 0; i < 460; i++) {
        const x = rand() * c.width;
        const y = rand() * c.height;
        const len = 12 + rand() * 34;
        const a = (rand() - 0.5) * 0.35;
        pctx.strokeStyle = rand() > 0.5 ? 'rgba(109,89,58,0.09)' : 'rgba(23,21,18,0.06)';
        pctx.beginPath();
        pctx.moveTo(x, y);
        pctx.lineTo(x + Math.cos(a) * len, y + Math.sin(a) * len);
        pctx.stroke();
      }
    }

    function resize() {
      const rect = canvas.getBoundingClientRect();
      width = Math.max(640, Math.floor(rect.width || 1280));
      height = Math.max(360, Math.floor(rect.height || 720));
      dpr = Math.min(2, global.devicePixelRatio || 1);
      canvas.width = Math.floor(width * dpr);
      canvas.height = Math.floor(height * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

      // Half-res fog canvas for ultra-fast smooth dynamic torch cones
      fogCanvas.width = Math.ceil(width * 0.5);
      fogCanvas.height = Math.ceil(height * 0.5);
    }

    function getGroundY() {
      return Math.floor(height * 0.765);
    }

    function wxToSx(wx, camX) {
      return wx - camX;
    }

    // --- Layer 1: Woodblock Sky, Siege Moon, Distant Burning Spires (0.18x parallax) ---
    function drawSkyAndFarCastle(engine) {
      const gY = getGroundY();
      const t = engine.runElapsedSec;
      const camX = engine.cameraX;

      // Parchment-slate woodblock night sky
      const skyGrad = ctx.createLinearGradient(0, 0, 0, gY);
      skyGrad.addColorStop(0, '#22252A');
      skyGrad.addColorStop(0.52, '#41464E');
      skyGrad.addColorStop(1, '#78756C');
      ctx.fillStyle = skyGrad;
      ctx.fillRect(0, 0, width, gY);

      // Subtle paper fiber overlay on sky
      ctx.save();
      ctx.globalAlpha = 0.22;
      const pat = ctx.createPattern(paperCanvas, 'repeat');
      if (pat) {
        ctx.fillStyle = pat;
        ctx.fillRect(0, 0, width, gY);
      }
      ctx.restore();

      // Woodblock carved diagonal sky hatch marks
      ctx.save();
      ctx.strokeStyle = 'rgba(23, 21, 18, 0.14)';
      ctx.lineWidth = 1;
      for (let x = -gY; x < width + gY; x += 26) {
        ctx.beginPath();
        ctx.moveTo(x, 0);
        ctx.lineTo(x + gY * 0.45, gY * 0.6);
        ctx.stroke();
      }
      ctx.restore();

      // Carved Pale Bone Siege Moon behind drifting woodcut clouds
      const moonX = width * 0.74 - camX * 0.04;
      const moonY = height * 0.17;
      ctx.save();
      ctx.fillStyle = PALETTE.blade;
      ctx.beginPath();
      ctx.arc(moonX, moonY, 42, 0, Math.PI * 2);
      ctx.fill();
      ctx.strokeStyle = PALETTE.ink;
      ctx.lineWidth = 1.6;
      ctx.stroke();
      // Drifting horizontal ink cloud bands across moon
      ctx.fillStyle = 'rgba(34, 37, 42, 0.72)';
      ctx.fillRect(moonX - 74 + Math.sin(t * 0.2) * 14, moonY - 8, 126, 9);
      ctx.fillRect(moonX - 42 - Math.sin(t * 0.16) * 10, moonY + 12, 114, 7);
      ctx.restore();

      // Far medieval burning city silhouette (0.18x parallax)
      const farBaseY = gY - 190;
      const farOff = -(camX * 0.18) % 640;
      ctx.save();
      ctx.fillStyle = '#2A2D33';
      for (let rep = -1; rep < Math.ceil(width / 640) + 2; rep++) {
        const bx = farOff + rep * 640;
        ctx.beginPath();
        ctx.moveTo(bx, gY);
        ctx.lineTo(bx, farBaseY - 40);
        ctx.lineTo(bx + 50, farBaseY - 40);
        ctx.lineTo(bx + 72, farBaseY - 115); // gothic cathedral spire
        ctx.lineTo(bx + 94, farBaseY - 40);
        ctx.lineTo(bx + 170, farBaseY - 40);
        ctx.lineTo(bx + 185, farBaseY - 86); // bastion keep
        ctx.lineTo(bx + 265, farBaseY - 86);
        ctx.lineTo(bx + 275, farBaseY - 32);
        ctx.lineTo(bx + 390, farBaseY - 32);
        ctx.lineTo(bx + 412, farBaseY - 130); // tall watchtower
        ctx.lineTo(bx + 455, farBaseY - 130);
        ctx.lineTo(bx + 470, farBaseY - 56);
        ctx.lineTo(bx + 560, farBaseY - 56);
        ctx.lineTo(bx + 585, farBaseY - 94);
        ctx.lineTo(bx + 640, farBaseY - 40);
        ctx.lineTo(bx + 640, gY);
        ctx.closePath();
        ctx.fill();

        // Distant burning fire beacons on spires
        const flick = 3 + Math.sin(t * 9 + rep) * 1.5;
        ctx.fillStyle = PALETTE.ember;
        ctx.beginPath();
        ctx.arc(bx + 225, farBaseY - 92, flick, 0, Math.PI * 2);
        ctx.arc(bx + 434, farBaseY - 136, flick * 1.2, 0, Math.PI * 2);
        ctx.fill();
        ctx.fillStyle = '#2A2D33';
      }

      // Arcing distant catapult fireballs in background sky!
      for (let i = 0; i < bgFireballs.length; i++) {
        const fb = bgFireballs[i];
        const phase = ((t + fb.t) % fb.dur) / fb.dur;
        if (phase < 0.55) {
          const k = phase / 0.55;
          const fx = width * (fb.x - 0.16 + k * 0.34);
          const fy = farBaseY - 30 - Math.sin(k * Math.PI) * 140;
          ctx.strokeStyle = 'rgba(226, 158, 82, 0.45)';
          ctx.lineWidth = 2;
          ctx.beginPath();
          ctx.moveTo(fx - 16, fy + 10);
          ctx.lineTo(fx, fy);
          ctx.stroke();
          ctx.fillStyle = PALETTE.blade;
          ctx.beginPath();
          ctx.arc(fx, fy, 3.2, 0, Math.PI * 2);
          ctx.fill();
        }
      }
      ctx.restore();
    }

    // --- Layer 2: Midground Medieval Wall, Gothic Arches, Archer Parapets (1.0x world aligned for archers!) ---
    function drawMidBattlementsAndRoad(engine) {
      const act = engine.getAct();
      const gY = getGroundY();
      const camX = engine.cameraX;
      const t = engine.runElapsedSec;
      const parapetY = gY - 200;

      // 1. Stone Fortress Wall & Gothic Recessed Arches behind the road
      ctx.save();
      ctx.fillStyle = PALETTE.paperDark;
      ctx.fillRect(0, parapetY, width, gY - parapetY);

      // Subtle paper grain on stone wall
      ctx.globalAlpha = 0.45;
      const pat = ctx.createPattern(paperCanvas, 'repeat');
      if (pat) {
        ctx.fillStyle = pat;
        ctx.fillRect(0, parapetY, width, gY - parapetY);
      }
      ctx.globalAlpha = 1;

      // Recessed stone masonry & gothic blind arches (Act 3 has open broken viaduct chasm arches!)
      const archSpan = 210;
      const startArch = Math.floor(camX / archSpan) - 1;
      const endArch = Math.ceil((camX + width) / archSpan) + 1;
      for (let a = startArch; a <= endArch; a++) {
        const ax = a * archSpan - camX;
        // Stone pillar
        ctx.fillStyle = PALETTE.ironDark;
        ctx.fillRect(ax, parapetY, 34, gY - parapetY);
        // Arch niche (deep dark chasm in Act 3 Broken Bridge, dark masonry niche in Act 1/2)
        ctx.fillStyle = engine.actIndex === 2 ? '#1A1D22' : 'rgba(38, 42, 48, 0.62)';
        ctx.beginPath();
        ctx.moveTo(ax + 44, gY);
        ctx.lineTo(ax + 44, parapetY + 62);
        ctx.quadraticCurveTo(ax + archSpan * 0.5 + 16, parapetY + 12, ax + archSpan - 12, parapetY + 62);
        ctx.lineTo(ax + archSpan - 12, gY);
        ctx.closePath();
        ctx.fill();

        // Carved stone highlight edge
        ctx.strokeStyle = 'rgba(232, 223, 204, 0.25)';
        ctx.lineWidth = 1.4;
        ctx.beginPath();
        ctx.moveTo(ax + 34, parapetY);
        ctx.lineTo(ax + 34, gY);
        ctx.stroke();

        // Hanging medieval battle banners on alternating pillars
        if (Math.abs(a) % 2 === 0) {
          drawWallBanner(ax + 17, parapetY + 26, t + a);
        }
      }

      // Upper battlement crenellations (merlons) where Archers perch!
      ctx.fillStyle = PALETTE.ink;
      ctx.fillRect(0, parapetY - 8, width, 18);
      const merlonSpacing = 44;
      const mStart = Math.floor(camX / merlonSpacing) - 1;
      const mEnd = Math.ceil((camX + width) / merlonSpacing) + 1;
      for (let m = mStart; m <= mEnd; m++) {
        const mx = m * merlonSpacing - camX;
        ctx.fillRect(mx, parapetY - 26, 24, 18);
        // White highlight edge on merlon
        ctx.fillStyle = 'rgba(232, 223, 204, 0.22)';
        ctx.fillRect(mx, parapetY - 26, 24, 2);
        ctx.fillStyle = PALETTE.ink;
      }

      // 2. Playable 2.5D Perspective Cobblestone Siege Road
      const roadGrad = ctx.createLinearGradient(0, gY - 20, 0, height);
      roadGrad.addColorStop(0, PALETTE.paperWarm);
      roadGrad.addColorStop(0.55, PALETTE.paper);
      roadGrad.addColorStop(1, PALETTE.paperDark);
      ctx.fillStyle = roadGrad;
      ctx.fillRect(0, gY - 12, width, height - gY + 12);

      // Perspective stone curb & road joints
      ctx.fillStyle = PALETTE.ink;
      ctx.fillRect(0, gY - 14, width, 5);
      ctx.strokeStyle = 'rgba(23, 21, 18, 0.24)';
      ctx.lineWidth = 1.4;
      const slabW = 92;
      const sStart = Math.floor(camX / slabW) - 1;
      const sEnd = Math.ceil((camX + width) / slabW) + 2;
      for (let s = sStart; s <= sEnd; s++) {
        const sx = s * slabW - camX;
        ctx.beginPath();
        ctx.moveTo(sx, gY - 10);
        ctx.lineTo(sx - 38, height);
        ctx.stroke();
      }
      // Horizontal cobble courses
      ctx.beginPath();
      ctx.moveTo(0, gY + 18);
      ctx.lineTo(width, gY + 18);
      ctx.moveTo(0, gY + 56);
      ctx.lineTo(width, gY + 56);
      ctx.stroke();

      // 3. Towering Fortress Exit Gate at end of Act
      const gateSx = wxToSx(act.length - 60, camX);
      if (gateSx < width + 220) {
        drawFortressGate(gateSx, gY, parapetY, engine.actIndex === 2);
      }

      // 4. Act 3 Dramatic Rain Streaks across broken bridge!
      if (engine.actIndex === 2) {
        ctx.strokeStyle = 'rgba(232, 223, 204, 0.22)';
        ctx.lineWidth = 1.2;
        for (let r = 0; r < 55; r++) {
          const rx = ((r * 137 + t * 290) % (width + 160)) - 80;
          const ry = ((r * 89 + t * 760) % (height + 80)) - 40;
          ctx.beginPath();
          ctx.moveTo(rx, ry);
          ctx.lineTo(rx - 12, ry + 26);
          ctx.stroke();
        }
      }
      ctx.restore();
    }

    function drawWallBanner(x, y, t) {
      const sway = Math.sin(t * 2.8) * 4;
      ctx.save();
      ctx.fillStyle = PALETTE.ink;
      ctx.beginPath();
      ctx.moveTo(x - 10, y);
      ctx.lineTo(x + 10, y);
      ctx.lineTo(x + 10 + sway, y + 66);
      ctx.lineTo(x + sway * 0.8, y + 52);
      ctx.lineTo(x - 10 + sway, y + 66);
      ctx.closePath();
      ctx.fill();
      // Subtle vermilion chevron
      ctx.fillStyle = PALETTE.vermilion;
      ctx.fillRect(x - 6 + sway * 0.3, y + 14, 12, 4);
      ctx.restore();
    }

    function drawFortressGate(x, gY, parapetY, isFinalMainGate) {
      ctx.save();
      ctx.fillStyle = PALETTE.ink;
      ctx.fillRect(x, parapetY - 40, 260, gY - parapetY + 60);
      // Heavy spiked oak portcullis archway
      ctx.fillStyle = isFinalMainGate ? PALETTE.straw : PALETTE.ironDark;
      ctx.beginPath();
      ctx.moveTo(x + 14, gY + 6);
      ctx.lineTo(x + 14, gY - 128);
      ctx.quadraticCurveTo(x + 68, gY - 178, x + 122, gY - 128);
      ctx.lineTo(x + 122, gY + 6);
      ctx.closePath();
      ctx.fill();
      // Iron portcullis lattice bars
      ctx.strokeStyle = PALETTE.ink;
      ctx.lineWidth = 4;
      for (let gx = x + 32; gx < x + 114; gx += 20) {
        ctx.beginPath();
        ctx.moveTo(gx, gY - 150);
        ctx.lineTo(gx, gY + 6);
        ctx.stroke();
      }
      for (let gy = gY - 120; gy < gY; gy += 28) {
        ctx.beginPath();
        ctx.moveTo(x + 14, gy);
        ctx.lineTo(x + 122, gy);
        ctx.stroke();
      }
      // Crisp vermilion objective target mark on gate
      ctx.strokeStyle = PALETTE.vermilionBright;
      ctx.lineWidth = 2.6;
      ctx.strokeRect(x + 8, gY - 144, 120, 148);
      ctx.restore();
    }

    // --- Layer 3: World Props, Corpses, Siege Ram, Allies, Enemies, Player ---
    function drawWorldEntities(engine) {
      const gY = getGroundY();
      const camX = engine.cameraX;
      const t = engine.runElapsedSec;

      // 1. Fallen enemy silhouettes on stone road
      for (let i = 0; i < engine.corpses.length; i++) {
        const c = engine.corpses[i];
        const sx = wxToSx(c.x, camX);
        if (sx < -100 || sx > width + 100) continue;
        ctx.save();
        ctx.translate(sx, gY + 6);
        ctx.scale(c.fallDir, 1);
        ctx.fillStyle = 'rgba(23, 21, 18, 0.72)';
        ctx.fillRect(-26, -7, 48, 9);
        ctx.beginPath();
        ctx.arc(24, -4, 6, 0, Math.PI * 2);
        ctx.fill();
        ctx.fillStyle = 'rgba(186, 37, 30, 0.55)';
        ctx.fillRect(-16, 1, 36, 3);
        ctx.restore();
      }

      // 1B. Boss Sticky Burning Oil-Tar Pools on Cobblestones (slows Siege Ram to 0.38x!)
      for (let i = 0; i < engine.tarPools.length; i++) {
        const tp = engine.tarPools[i];
        const tsx = wxToSx(tp.x, camX);
        if (tsx < -tp.halfW - 40 || tsx > width + tp.halfW + 40) continue;
        const fade = tp.life > tp.maxLife - 1.2 ? clamp((tp.maxLife - tp.life) / 1.2, 0, 1) : 1;
        ctx.save();
        ctx.globalAlpha = fade;
        // Thick glossy obsidian tar slick
        ctx.fillStyle = 'rgba(13, 12, 10, 0.90)';
        ctx.beginPath();
        ctx.ellipse(tsx, gY + 6, tp.halfW, 11, 0, 0, Math.PI * 2);
        ctx.fill();
        ctx.strokeStyle = PALETTE.vermilionBright;
        ctx.lineWidth = 1.6;
        ctx.stroke();
        // Dancing low tar flames along the pool surface
        for (let f = -tp.halfW + 18; f <= tp.halfW - 18; f += 28) {
          const fh = 8 + Math.sin(t * 16 + f * 0.2) * 4;
          ctx.fillStyle = PALETTE.ember;
          ctx.beginPath();
          ctx.moveTo(tsx + f - 6, gY + 3);
          ctx.lineTo(tsx + f, gY + 3 - fh);
          ctx.lineTo(tsx + f + 6, gY + 3);
          ctx.closePath();
          ctx.fill();
        }
        ctx.restore();
      }

      // 2. Timber Barricades
      for (let i = 0; i < engine.barricades.length; i++) {
        const b = engine.barricades[i];
        if (b.broken) continue;
        const sx = wxToSx(b.x, camX);
        if (sx < -100 || sx > width + 100) continue;
        drawBarricade(sx, gY, b);
      }

      // 2B. Boss Dropped Glowing Iron Road-Wedge Spikes (HALTS Ram until chopped 2x!)
      for (let i = 0; i < engine.ironSpikes.length; i++) {
        const sp = engine.ironSpikes[i];
        const ssx = wxToSx(sp.x, camX);
        if (ssx < -100 || ssx > width + 100) continue;
        ctx.save();
        // Ground danger target while spike drops from Giant's Right Hand
        if (sp.falling) {
          ctx.strokeStyle = PALETTE.vermilionBright;
          ctx.lineWidth = 2;
          ctx.setLineDash([6, 4]);
          ctx.beginPath();
          ctx.ellipse(ssx, gY + 6, 36, 8, 0, 0, Math.PI * 2);
          ctx.stroke();
          ctx.setLineDash([]);
        }
        ctx.translate(ssx, gY + sp.y);
        if (sp.hitFlash > 0) ctx.translate(3, 0);
        // Heavy jagged iron wedge driven into the cobblestone road
        ctx.fillStyle = sp.hitFlash > 0 ? PALETTE.blade : '#1F2228';
        ctx.strokeStyle = PALETTE.vermilionBright;
        ctx.lineWidth = 2.4;
        ctx.beginPath();
        ctx.moveTo(-22, 6);
        ctx.lineTo(-14, -46);
        ctx.lineTo(-4, -36);
        ctx.lineTo(4, -58);
        ctx.lineTo(14, -38);
        ctx.lineTo(22, 6);
        ctx.closePath();
        ctx.fill();
        ctx.stroke();
        // Glowing red-hot iron core seam + chop-me glint star!
        ctx.strokeStyle = PALETTE.ember;
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.moveTo(2, -46);
        ctx.lineTo(2, -6);
        ctx.stroke();
        if (!sp.falling) {
          const gp = 0.65 + Math.sin(t * 12) * 0.35;
          ctx.globalAlpha = gp;
          drawFourPointGlint(2, -34, 14, PALETTE.blade, PALETTE.vermilionBright);
        }
        ctx.restore();
      }

      // 3. Act-2 Rescue Cage (暗渠囚笼)
      if (engine.cage && !engine.cage.rescued) {
        const cx = wxToSx(engine.cage.x, camX);
        if (cx > -120 && cx < width + 120) {
          drawRescueCage(cx, gY, t);
        }
      }

      // 4. Medieval Siege Battering Ram (攻城木锤)
      const ramSx = wxToSx(engine.ram.x, camX);
      if (ramSx > -180 && ramSx < width + 180) {
        drawSiegeRam(ramSx, gY, engine);
      }

      // 4B. Dead-Cells-Giant Foreground Articulated Hands & Falling Meteors (reach OVER parapet onto bridge!)
      drawGiantHandsAndMeteors(engine);

      // 5. Squad Allies (Thronefall 3-Formation controllable soldier crew!)
      for (let i = 0; i < engine.allies.length; i++) {
        const a = engine.allies[i];
        if (a.state === 'DEAD') continue;
        const sx = wxToSx(a.x, camX);
        if (sx < -100 || sx > width + 100) continue;
        drawAllyGuardsman(sx, gY, a, engine.formation, t);
      }

      // 6. Enemies (all 6 medieval archetypes!)
      for (let i = 0; i < engine.enemies.length; i++) {
        const e = engine.enemies[i];
        if (!e.alive) continue;
        const sx = wxToSx(e.x, camX);
        if (sx < -140 || sx > width + 140) continue;
        drawEnemy(sx, gY + e.yOffset, e, engine);
      }

      // 7. Player Roll Afterimages + Player Knight Captain
      const p = engine.player;
      for (let i = 0; i < p.afterimages.length; i++) {
        const ai = p.afterimages[i];
        const sx = wxToSx(ai.x, camX);
        ctx.save();
        ctx.globalAlpha = (1 - ai.life / ai.maxLife) * 0.42;
        drawPlayerKnight(sx, gY, ai.facing, { isAfterimage: true, rolling: true });
        ctx.restore();
      }
      if (p.alive) {
        const hurtBlink = p.invulnTimer > 0 && p.rollTimer <= 0 && Math.floor(t * 20) % 2 === 0;
        ctx.save();
        if (hurtBlink) ctx.globalAlpha = 0.55;
        drawPlayerKnight(wxToSx(p.x, camX), gY, p.facing, {
          rolling: p.rollTimer > 0,
          slashing: p.slashTimer > 0,
          pushingRam: p.isPushingRam,
          torchLit: engine.torchLit,
          walkPhase: p.walkPhase,
          t
        });
        ctx.restore();
      }

      // 8. Flying Crossbow Arrows (original crimson vs Act-3 FIRE ARROWS vs deflected bone-white lightning!)
      for (let i = 0; i < engine.arrows.length; i++) {
        const ar = engine.arrows[i];
        const sx = wxToSx(ar.x, camX);
        const sy = gY + ar.y;
        const ang = Math.atan2(ar.vy, ar.vx);
        ctx.save();
        ctx.translate(sx, sy);
        ctx.rotate(ang);
        ctx.strokeStyle = ar.deflected ? PALETTE.blade : ar.isFire ? PALETTE.ember : PALETTE.vermilionBright;
        ctx.lineWidth = ar.deflected ? 3.6 : ar.isFire ? 3.0 : 2.2;
        ctx.beginPath();
        ctx.moveTo(ar.deflected ? -46 : ar.isFire ? -34 : -26, 0);
        ctx.lineTo(12, 0);
        ctx.stroke();
        ctx.strokeStyle = PALETTE.ink;
        ctx.lineWidth = 2.2;
        ctx.beginPath();
        ctx.moveTo(-14, 0);
        ctx.lineTo(14, 0);
        ctx.stroke();
        ctx.fillStyle = ar.deflected ? PALETTE.blade : ar.isFire ? PALETTE.ember : PALETTE.vermilionBright;
        ctx.beginPath();
        ctx.moveTo(18, 0);
        ctx.lineTo(8, -4.5);
        ctx.lineTo(8, 4.5);
        ctx.closePath();
        ctx.fill();
        if (ar.isFire && !ar.deflected) {
          ctx.fillStyle = PALETTE.blade;
          ctx.beginPath();
          ctx.arc(13, 0, 3.5, 0, Math.PI * 2);
          ctx.fill();
        }
        ctx.restore();
      }

      // 8B. Boss Flying Parabolic Fire-Oil Barrels (Nintendo-style bat-back projectile!)
      for (let i = 0; i < engine.oilBarrels.length; i++) {
        const b = engine.oilBarrels[i];
        const bsx = wxToSx(b.x, camX);
        const bsy = gY + b.y;
        const nearPlayer = !b.reflected && Math.hypot(b.x - engine.player.x, b.y - -40) < 235;
        ctx.save();
        ctx.translate(bsx, bsy);

        // Crisp Nintendo reflect-window target ring when barrel arcs near player!
        if (nearPlayer) {
          const pulse = 26 + Math.sin(t * 22) * 3.5;
          ctx.strokeStyle = PALETTE.blade;
          ctx.lineWidth = 2.2;
          ctx.setLineDash([6, 4]);
          ctx.beginPath();
          ctx.arc(0, 0, pulse, 0, Math.PI * 2);
          ctx.stroke();
          ctx.setLineDash([]);
        }
        // Comet glow when reflected back at Boss!
        if (b.reflected) {
          ctx.strokeStyle = PALETTE.blade;
          ctx.lineWidth = 5;
          ctx.beginPath();
          ctx.moveTo(-Math.sign(b.vx) * 44, -Math.sign(b.vy) * 10);
          ctx.lineTo(0, 0);
          ctx.stroke();
          ctx.strokeStyle = PALETTE.vermilionBright;
          ctx.lineWidth = 2.4;
          ctx.beginPath();
          ctx.arc(0, 0, 22, 0, Math.PI * 2);
          ctx.stroke();
        }
        ctx.rotate(b.rot);
        ctx.fillStyle = b.reflected ? PALETTE.blade : PALETTE.strawLight;
        ctx.strokeStyle = PALETTE.ink;
        ctx.lineWidth = 2.4;
        ctx.fillRect(-13, -16, 26, 32);
        ctx.strokeRect(-13, -16, 26, 32);
        // Iron barrel bands
        ctx.fillStyle = PALETTE.ink;
        ctx.fillRect(-14, -9, 28, 3.5);
        ctx.fillRect(-14, 5, 28, 3.5);
        // Blazing fire top
        ctx.fillStyle = b.reflected ? PALETTE.vermilionBright : PALETTE.ember;
        ctx.beginPath();
        ctx.moveTo(-8, -16);
        ctx.lineTo(0, -32);
        ctx.lineTo(8, -16);
        ctx.closePath();
        ctx.fill();
        ctx.restore();
      }

      // 9. Katana-ZERO Crescent Slash Arcs!
      for (let i = 0; i < engine.slashArcs.length; i++) {
        const arc = engine.slashArcs[i];
        const sx = wxToSx(arc.x, camX);
        const sy = gY + arc.y;
        const frac = arc.life / arc.maxLife;
        ctx.save();
        ctx.translate(sx, sy);
        ctx.scale(arc.dir, 1);
        ctx.rotate(arc.angle);
        ctx.globalAlpha = 1 - frac;

        if (arc.isDeflect) {
          // Dramatic wide diagonal Katana-ZERO parry slash cut + cross star!
          ctx.strokeStyle = PALETTE.blade;
          ctx.lineWidth = 7 * (1 - frac);
          ctx.beginPath();
          ctx.moveTo(-78, -52);
          ctx.lineTo(96, 48);
          ctx.stroke();
          ctx.strokeStyle = PALETTE.vermilionBright;
          ctx.lineWidth = 3 * (1 - frac);
          ctx.beginPath();
          ctx.moveTo(-64, -62);
          ctx.lineTo(106, 38);
          ctx.stroke();
          drawFourPointGlint(10, -4, 34 * (1 - frac * 0.5), PALETTE.blade, PALETTE.vermilionBright);
        } else {
          // Sweeping curved sword crescent
          ctx.strokeStyle = PALETTE.blade;
          ctx.lineWidth = 8 * (1 - frac);
          ctx.beginPath();
          ctx.arc(-10, 4, 62, -1.25, 0.95);
          ctx.stroke();
          ctx.strokeStyle = PALETTE.vermilionBright;
          ctx.lineWidth = 2.6 * (1 - frac);
          ctx.beginPath();
          ctx.arc(-6, 4, 68, -1.1, 0.8);
          ctx.stroke();
        }
        ctx.restore();
      }

      // 10. Particles (ink splatters, timber splinters, metallic sparks, fire embers, dust)
      for (let i = 0; i < engine.particles.length; i++) {
        const pt = engine.particles[i];
        const sx = wxToSx(pt.x, camX);
        const sy = gY + pt.y;
        const alpha = clamp(1 - pt.life / pt.maxLife, 0, 1);
        ctx.save();
        ctx.globalAlpha = alpha;
        ctx.translate(sx, sy);
        ctx.rotate(pt.rot);
        if (pt.kind === 'spark') {
          ctx.fillStyle = PALETTE.blade;
          ctx.fillRect(-pt.size * 1.6, -1.3, pt.size * 3.2, 2.6);
        } else if (pt.kind === 'ember') {
          ctx.fillStyle = i % 2 === 0 ? PALETTE.blade : PALETTE.ember;
          ctx.fillRect(-pt.size * 0.6, -pt.size * 0.6, pt.size * 1.2, pt.size * 1.2);
        } else if (pt.kind === 'wood') {
          ctx.fillStyle = PALETTE.strawLight;
          ctx.strokeStyle = PALETTE.ink;
          ctx.lineWidth = 1;
          ctx.fillRect(-pt.size, -pt.size * 0.35, pt.size * 2, pt.size * 0.7);
          ctx.strokeRect(-pt.size, -pt.size * 0.35, pt.size * 2, pt.size * 0.7);
        } else if (pt.kind === 'crimson') {
          ctx.fillStyle = PALETTE.vermilionBright;
          ctx.fillRect(-pt.size * 0.6, -pt.size * 0.6, pt.size * 1.2, pt.size * 1.2);
        } else if (pt.kind === 'dust') {
          ctx.fillStyle = PALETTE.paperDark;
          ctx.beginPath();
          ctx.arc(0, 0, pt.size, 0, Math.PI * 2);
          ctx.fill();
        } else {
          ctx.fillStyle = PALETTE.ink;
          ctx.fillRect(-pt.size * 0.6, -pt.size * 0.6, pt.size * 1.2, pt.size * 1.2);
        }
        ctx.restore();
      }
    }

    function drawFourPointGlint(x, y, radius, innerColor, outerColor) {
      ctx.save();
      ctx.translate(x, y);
      ctx.fillStyle = outerColor;
      ctx.beginPath();
      ctx.moveTo(0, -radius);
      ctx.lineTo(radius * 0.22, -radius * 0.22);
      ctx.lineTo(radius, 0);
      ctx.lineTo(radius * 0.22, radius * 0.22);
      ctx.lineTo(0, radius);
      ctx.lineTo(-radius * 0.22, radius * 0.22);
      ctx.lineTo(-radius, 0);
      ctx.lineTo(-radius * 0.22, -radius * 0.22);
      ctx.closePath();
      ctx.fill();

      ctx.fillStyle = innerColor;
      ctx.beginPath();
      ctx.arc(0, 0, radius * 0.28, 0, Math.PI * 2);
      ctx.fill();
      ctx.restore();
    }

    function drawBarricade(x, gY, b) {
      ctx.save();
      ctx.translate(x, gY);
      if (b.hitFlash > 0) ctx.translate(3, 0);
      const scale = b.heavy ? 1.22 : 0.95;
      ctx.scale(scale, scale);

      // Spiked medieval cheval-de-frise
      ctx.strokeStyle = PALETTE.ink;
      ctx.lineWidth = 9;
      ctx.beginPath();
      ctx.moveTo(-26, 6);
      ctx.lineTo(22, -52);
      ctx.moveTo(-18, -52);
      ctx.lineTo(26, 6);
      ctx.moveTo(-30, -18);
      ctx.lineTo(30, -18);
      ctx.stroke();

      ctx.strokeStyle = b.hitFlash > 0 ? PALETTE.blade : PALETTE.strawLight;
      ctx.lineWidth = 4.5;
      ctx.beginPath();
      ctx.moveTo(-26, 6);
      ctx.lineTo(22, -52);
      ctx.moveTo(-18, -52);
      ctx.lineTo(26, 6);
      ctx.stroke();

      // Iron spike tips
      ctx.fillStyle = b.heavy ? PALETTE.vermilion : PALETTE.blade;
      ctx.fillRect(19, -56, 6, 6);
      ctx.fillRect(-21, -56, 6, 6);
      ctx.restore();
    }

    function drawRescueCage(x, gY, t) {
      ctx.save();
      ctx.translate(x, gY);
      // Wooden & iron cage frame
      ctx.fillStyle = 'rgba(23, 21, 18, 0.72)';
      ctx.fillRect(-34, -76, 68, 76);
      // Caged ally silhouette inside waving slightly
      ctx.fillStyle = PALETTE.ironLight;
      ctx.beginPath();
      ctx.arc(0, -52, 8, 0, Math.PI * 2);
      ctx.fill();
      ctx.fillRect(-9, -43, 18, 34);
      // Iron vertical bars
      ctx.strokeStyle = PALETTE.paper;
      ctx.lineWidth = 3;
      ctx.strokeRect(-34, -76, 68, 76);
      for (let bx = -20; bx <= 20; bx += 14) {
        ctx.beginPath();
        ctx.moveTo(bx, -76);
        ctx.lineTo(bx, 0);
        ctx.stroke();
      }
      // Pulsing golden-crimson iron padlock icon (zero text!)
      const pulse = 0.72 + Math.sin(t * 6) * 0.28;
      ctx.globalAlpha = pulse;
      ctx.strokeStyle = PALETTE.ember;
      ctx.lineWidth = 2.4;
      ctx.beginPath();
      ctx.arc(0, -48, 7, Math.PI, 0);
      ctx.stroke();
      ctx.fillStyle = PALETTE.vermilionBright;
      ctx.fillRect(-9, -46, 18, 14);
      ctx.strokeStyle = PALETTE.blade;
      ctx.lineWidth = 1.4;
      ctx.strokeRect(-9, -46, 18, 14);
      ctx.restore();
    }

    function drawAnchorStake(sx, ramSx, gY, stake, t) {
      ctx.save();
      // Heavy iron chain stretching from Siege Ram front axle to Anchor Stake!
      ctx.strokeStyle = PALETTE.ink;
      ctx.lineWidth = 5;
      ctx.beginPath();
      ctx.moveTo(ramSx + 48, gY - 12);
      ctx.quadraticCurveTo((ramSx + 48 + sx) * 0.5, gY + 6, sx, gY - 14);
      ctx.stroke();
      ctx.strokeStyle = stake.hitFlash > 0 ? PALETTE.blade : PALETTE.vermilionBright;
      ctx.lineWidth = 2.2;
      ctx.setLineDash([7, 5]);
      ctx.beginPath();
      ctx.moveTo(ramSx + 48, gY - 12);
      ctx.quadraticCurveTo((ramSx + 48 + sx) * 0.5, gY + 6, sx, gY - 14);
      ctx.stroke();
      ctx.setLineDash([]);

      // Heavy spiked iron mooring stake driven into cobblestones
      ctx.translate(sx, gY);
      if (stake.hitFlash > 0) ctx.translate(3, 0);
      ctx.fillStyle = stake.hitFlash > 0 ? PALETTE.blade : PALETTE.ironDark;
      ctx.strokeStyle = PALETTE.vermilionBright;
      ctx.lineWidth = 2.2;
      ctx.beginPath();
      ctx.moveTo(-12, 4);
      ctx.lineTo(-9, -42);
      ctx.lineTo(0, -52);
      ctx.lineTo(9, -42);
      ctx.lineTo(12, 4);
      ctx.closePath();
      ctx.fill();
      ctx.stroke();
      // Pulsing cleave glint showing it can be chopped!
      const p = 0.65 + Math.sin(t * 10) * 0.35;
      ctx.globalAlpha = p;
      drawFourPointGlint(0, -28, 13, PALETTE.blade, PALETTE.vermilionBright);
      ctx.restore();
    }

    function drawSiegeRam(x, gY, engine) {
      const ram = engine.ram;
      const lit = engine.torchLit && ram.captured;
      const t = engine.runElapsedSec;

      ctx.save();
      ctx.translate(x, gY - 24);
      if (ram.hitFlash > 0) ctx.translate((Math.random() - 0.5) * 6, 0);

      // Ground shadow
      ctx.fillStyle = 'rgba(13, 12, 10, 0.45)';
      ctx.beginPath();
      ctx.ellipse(0, 28, 74, 11, 0, 0, Math.PI * 2);
      ctx.fill();

      // Suspended heavy battering timber beam + sculpted iron ram's head!
      const swing = ram.vx > 10 ? Math.sin(t * 9) * 5 : 0;
      ctx.fillStyle = PALETTE.ironDark;
      ctx.fillRect(-52 + swing, -8, 124, 16);
      ctx.fillStyle = PALETTE.ink;
      ctx.beginPath();
      ctx.moveTo(68 + swing, -15);
      ctx.lineTo(90 + swing, -6);
      ctx.lineTo(88 + swing, 12);
      ctx.lineTo(68 + swing, 16);
      ctx.closePath();
      ctx.fill();
      ctx.strokeStyle = PALETTE.blade;
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.moveTo(72 + swing, -10);
      ctx.lineTo(86 + swing, -4);
      ctx.stroke();

      // Pitched medieval siege pent-roof with woodcut shingle courses
      ctx.fillStyle = ram.hitFlash > 0 ? PALETTE.vermilion : PALETTE.straw;
      ctx.strokeStyle = PALETTE.ink;
      ctx.lineWidth = 3;
      ctx.beginPath();
      ctx.moveTo(-60, -10);
      ctx.lineTo(-38, -62);
      ctx.lineTo(42, -62);
      ctx.lineTo(62, -10);
      ctx.closePath();
      ctx.fill();
      ctx.stroke();

      // Carved timber ribs & roof ridge
      ctx.strokeStyle = PALETTE.ink;
      ctx.lineWidth = 2;
      for (let rx = -34; rx <= 38; rx += 14) {
        ctx.beginPath();
        ctx.moveTo(rx, -62);
        ctx.lineTo(rx * 1.42, -10);
        ctx.stroke();
      }
      ctx.strokeStyle = PALETTE.paper;
      ctx.lineWidth = 2.2;
      ctx.beginPath();
      ctx.moveTo(-36, -59);
      ctx.lineTo(40, -59);
      ctx.stroke();

      // Heavy iron-bound chassis
      ctx.fillStyle = PALETTE.ink;
      ctx.fillRect(-60, -10, 120, 14);

      // Spoked medieval iron-rimmed wheels (spin fast when blazing!)
      [-38, 36].forEach((wx) => {
        ctx.save();
        ctx.translate(wx, 14);
        ctx.rotate(ram.wheelAngle);
        ctx.fillStyle = PALETTE.strawLight;
        ctx.strokeStyle = PALETTE.ink;
        ctx.lineWidth = 5;
        ctx.beginPath();
        ctx.arc(0, 0, 18, 0, Math.PI * 2);
        ctx.fill();
        ctx.stroke();
        ctx.lineWidth = 2.2;
        for (let sp = 0; sp < 4; sp++) {
          const a = (sp * Math.PI) / 4;
          ctx.beginPath();
          ctx.moveTo(-Math.cos(a) * 16, -Math.sin(a) * 16);
          ctx.lineTo(Math.cos(a) * 16, Math.sin(a) * 16);
          ctx.stroke();
        }
        ctx.fillStyle = PALETTE.ink;
        ctx.beginPath();
        ctx.arc(0, 0, 4.5, 0, Math.PI * 2);
        ctx.fill();
        ctx.restore();
      });

      // Bow Brazier Mounted on Ram Front — ROARS with woodcut fire in LIT CHARGE mode!
      ctx.fillStyle = PALETTE.ink;
      ctx.fillRect(46, -56, 16, 10);
      if (lit) {
        const flick = Math.sin(t * 22) * 5;
        ctx.fillStyle = PALETTE.ember;
        ctx.beginPath();
        ctx.moveTo(44, -56);
        ctx.lineTo(52 - flick * 0.4, -84 - flick);
        ctx.lineTo(64, -56);
        ctx.closePath();
        ctx.fill();
        ctx.fillStyle = PALETTE.blade;
        ctx.beginPath();
        ctx.moveTo(48, -56);
        ctx.lineTo(54, -74 - flick * 0.5);
        ctx.lineTo(60, -56);
        ctx.closePath();
        ctx.fill();
      }

      // Burning flames on Ram roof when ignited by Saboteur / Act-3 Fire Arrows!
      if (ram.burningTimer > 0) {
        for (let f = -26; f <= 26; f += 26) {
          const fh = 18 + Math.sin(t * 20 + f) * 7;
          ctx.fillStyle = PALETTE.vermilionBright;
          ctx.beginPath();
          ctx.moveTo(f - 10, -60);
          ctx.lineTo(f, -60 - fh);
          ctx.lineTo(f + 10, -60);
          ctx.closePath();
          ctx.fill();
          ctx.fillStyle = PALETTE.ember;
          ctx.beginPath();
          ctx.moveTo(f - 6, -60);
          ctx.lineTo(f, -60 - fh * 0.65);
          ctx.lineTo(f + 6, -60);
          ctx.closePath();
          ctx.fill();
        }
      }

      // Captured Banner (flutters fiercely horizontally during 2.4x fire charge!)
      ctx.strokeStyle = PALETTE.ink;
      ctx.lineWidth = 2.8;
      ctx.beginPath();
      ctx.moveTo(-6, -62);
      ctx.lineTo(-6, -98);
      ctx.stroke();
      const wave = Math.sin(t * (lit ? 18 : 6)) * (lit ? 5 : 2);
      const len = ram.vx > 80 ? 40 : 28;
      ctx.fillStyle = ram.captured ? PALETTE.vermilion : PALETTE.ironDark;
      ctx.beginPath();
      ctx.moveTo(-6, -96);
      ctx.lineTo(-6 - len, -90 + wave);
      ctx.lineTo(-6 - len + 7, -84 + wave * 0.6);
      ctx.lineTo(-6 - len, -78 + wave);
      ctx.lineTo(-6, -77);
      ctx.closePath();
      ctx.fill();

      // Chains & padlock icon if still locked in Act 1 (zero noisy floating text!)
      if (!ram.captured) {
        ctx.strokeStyle = PALETTE.vermilionBright;
        ctx.lineWidth = 3.2;
        ctx.setLineDash([6, 4]);
        ctx.beginPath();
        ctx.moveTo(-62, 10);
        ctx.lineTo(-78, 26);
        ctx.moveTo(62, 10);
        ctx.lineTo(78, 26);
        ctx.stroke();
        ctx.setLineDash([]);
        // Glowing padlock icon above roof
        const pulse = 0.75 + Math.sin(t * 7) * 0.25;
        ctx.save();
        ctx.globalAlpha = pulse;
        ctx.strokeStyle = PALETTE.blade;
        ctx.lineWidth = 2.4;
        ctx.beginPath();
        ctx.arc(0, -90, 8, Math.PI, 0);
        ctx.stroke();
        ctx.fillStyle = PALETTE.vermilionBright;
        ctx.fillRect(-10, -89, 20, 15);
        ctx.strokeRect(-10, -89, 20, 15);
        ctx.restore();
      } else {
        // Compact durability notches right on roof crest
        const notchW = 8;
        const startX = -(ram.maxDurability * (notchW + 3)) * 0.5;
        for (let d = 0; d < ram.maxDurability; d++) {
          ctx.fillStyle = d < Math.ceil(ram.durability) ? (ram.durability <= 3 ? PALETTE.vermilionBright : PALETTE.blade) : 'rgba(23,21,18,0.65)';
          ctx.strokeStyle = PALETTE.ink;
          ctx.lineWidth = 1;
          ctx.fillRect(startX + d * (notchW + 3), -74, notchW, 5);
          ctx.strokeRect(startX + d * (notchW + 3), -74, notchW, 5);
        }
        // Diegetic halted-wheel crimson X icon when blocked (zero text box!)
        if (ram.blockedByEnemy) {
          ctx.save();
          ctx.strokeStyle = PALETTE.vermilionBright;
          ctx.lineWidth = 3;
          ctx.beginPath();
          ctx.moveTo(-8, -98);
          ctx.lineTo(8, -82);
          ctx.moveTo(8, -98);
          ctx.lineTo(-8, -82);
          ctx.stroke();
          ctx.restore();
        }
      }

      ctx.restore();
    }

    function drawPlayerKnight(x, gY, facing, o) {
      const dir = facing >= 0 ? 1 : -1;
      const walk = Math.sin(o.walkPhase || 0) * 7;

      ctx.save();
      ctx.translate(x, gY);
      ctx.scale(dir, 1);

      // Ground contact shadow
      if (!o.isAfterimage) {
        ctx.fillStyle = 'rgba(13, 12, 10, 0.42)';
        ctx.beginPath();
        ctx.ellipse(0, 6, 22, 5.5, 0, 0, Math.PI * 2);
        ctx.fill();
      }

      if (o.rolling) {
        // Sleek crouched Katana-ZERO combat roll silhouette!
        ctx.fillStyle = PALETTE.ink;
        ctx.beginPath();
        ctx.ellipse(0, -18, 22, 15, 0.25, 0, Math.PI * 2);
        ctx.fill();
        ctx.strokeStyle = PALETTE.blade;
        ctx.lineWidth = 2.2;
        ctx.beginPath();
        ctx.arc(0, -18, 20, -1.2, 0.8);
        ctx.stroke();
        ctx.restore();
        return;
      }

      // Flowing knight war-cape
      ctx.fillStyle = PALETTE.ink;
      const capeWave = Math.sin((o.t || 0) * 8) * 4;
      ctx.beginPath();
      ctx.moveTo(-6, -46);
      ctx.lineTo(-32 - Math.abs(walk), -14 + capeWave);
      ctx.lineTo(-22, -4 + capeWave * 0.5);
      ctx.lineTo(-4, -12);
      ctx.closePath();
      ctx.fill();

      // Striding armored legs
      ctx.beginPath();
      ctx.moveTo(-5, -18);
      ctx.lineTo(-10 - walk, 5);
      ctx.lineTo(-2 - walk, 5);
      ctx.lineTo(3, -15);
      ctx.lineTo(10 + walk, 5);
      ctx.lineTo(17 + walk, 5);
      ctx.lineTo(10, -18);
      ctx.closePath();
      ctx.fill();

      // Plated cuirass (leans forward physically when personally pushing Siege Ram!)
      if (o.pushingRam) {
        ctx.save();
        ctx.rotate(0.24);
        ctx.fillRect(-8, -48, 21, 32);
        ctx.restore();
      } else {
        ctx.fillRect(-10, -48, 21, 32);
      }

      // Sculpted medieval sallet helmet + plume
      ctx.beginPath();
      ctx.moveTo(-11, -50);
      ctx.lineTo(-1, -69);
      ctx.lineTo(13, -59);
      ctx.lineTo(17, -49);
      ctx.lineTo(-13, -48);
      ctx.closePath();
      ctx.fill();
      // Vermilion crest tuft on player helm (tiny focal signature!)
      ctx.fillStyle = PALETTE.vermilionBright;
      ctx.beginPath();
      ctx.moveTo(-4, -67);
      ctx.lineTo(-18, -60 + capeWave * 0.4);
      ctx.lineTo(-8, -56);
      ctx.closePath();
      ctx.fill();

      // White woodcut armor highlight strokes
      ctx.strokeStyle = PALETTE.blade;
      ctx.lineWidth = 1.9;
      ctx.beginPath();
      ctx.moveTo(2, -65);
      ctx.lineTo(12, -52);
      ctx.moveTo(8, -42);
      ctx.lineTo(8, -22);
      ctx.stroke();

      // Off-hand Torch when lit!
      if (o.torchLit && !o.isAfterimage) {
        ctx.strokeStyle = PALETTE.straw;
        ctx.lineWidth = 3.5;
        ctx.beginPath();
        ctx.moveTo(8, -32);
        ctx.lineTo(22, -48);
        ctx.stroke();
        const tf = Math.sin((o.t || 0) * 24) * 3;
        ctx.fillStyle = PALETTE.ember;
        ctx.beginPath();
        ctx.moveTo(17, -48);
        ctx.lineTo(23, -64 - tf);
        ctx.lineTo(28, -48);
        ctx.closePath();
        ctx.fill();
        ctx.fillStyle = PALETTE.blade;
        ctx.beginPath();
        ctx.arc(22, -52, 4, 0, Math.PI * 2);
        ctx.fill();
      }

      // Long Medieval Broadsword (follows slash swing!)
      ctx.save();
      ctx.translate(6, -34);
      ctx.rotate(o.slashing ? 0.95 : -0.45);
      ctx.strokeStyle = PALETTE.blade;
      ctx.lineWidth = 3.2;
      ctx.beginPath();
      ctx.moveTo(0, 4);
      ctx.lineTo(44, -22);
      ctx.stroke();
      ctx.strokeStyle = PALETTE.ink;
      ctx.lineWidth = 1.4;
      ctx.beginPath();
      ctx.moveTo(-4, -2);
      ctx.lineTo(8, 8);
      ctx.stroke();
      ctx.restore();

      ctx.restore();

      // Crisp effort wind-streaks behind shoulder when personally pushing the Siege Ram (zero floating text!)
      if (o.pushingRam && !o.isAfterimage) {
        ctx.save();
        ctx.strokeStyle = 'rgba(247, 240, 223, 0.72)';
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.moveTo(x - 24, gY - 40);
        ctx.lineTo(x - 44, gY - 40);
        ctx.moveTo(x - 20, gY - 26);
        ctx.lineTo(x - 38, gY - 26);
        ctx.stroke();
        ctx.restore();
      }
    }

    function drawAllyGuardsman(x, gY, a, formation, t) {
      const dir = a.facing >= 0 ? 1 : -1;
      const isSnake = formation === FORMATION.SNAKE && a.state === 'PUSHING';
      const isCircle = formation === FORMATION.CIRCLE && a.state === 'PUSHING';
      const walk = a.state === 'PUSHING' || a.state === 'RECALLING' ? Math.sin(a.walkPhase) * (isSnake ? 7.5 : 5) : 0;

      // Planted medieval woodblock anchor banner right beside HOLDING soldier!
      if (a.state === 'HOLDING') {
        const fx = x + 16;
        const sway = Math.sin((t || 0) * 6 + a.slotIdx) * 3;
        ctx.save();
        ctx.strokeStyle = PALETTE.blade;
        ctx.lineWidth = 2.4;
        ctx.beginPath();
        ctx.moveTo(fx, gY + 4);
        ctx.lineTo(fx, gY - 76);
        ctx.stroke();
        // Vermilion-ink pennant with "守"
        ctx.fillStyle = PALETTE.vermilion;
        ctx.strokeStyle = PALETTE.ink;
        ctx.lineWidth = 1.4;
        ctx.beginPath();
        ctx.moveTo(fx, gY - 76);
        ctx.lineTo(fx + 24, gY - 72 + sway);
        ctx.lineTo(fx + 18, gY - 62 + sway * 0.6);
        ctx.lineTo(fx + 24, gY - 52 + sway);
        ctx.lineTo(fx, gY - 52);
        ctx.closePath();
        ctx.fill();
        ctx.stroke();
        ctx.fillStyle = PALETTE.blade;
        ctx.font = '900 10px "Noto Serif SC", "Songti SC", serif';
        ctx.textAlign = 'center';
        ctx.fillText('守', fx + 10, gY - 60 + sway * 0.4);
        // Ground anchor circle around holding spot
        ctx.strokeStyle = 'rgba(226, 158, 82, 0.72)';
        ctx.lineWidth = 1.6;
        ctx.setLineDash([5, 4]);
        ctx.beginPath();
        ctx.ellipse(x, gY + 5, 30, 6.5, 0, 0, Math.PI * 2);
        ctx.stroke();
        ctx.restore();
      }

      ctx.save();
      ctx.translate(x, gY);
      ctx.scale(dir, 1);

      ctx.fillStyle = 'rgba(13, 12, 10, 0.36)';
      ctx.beginPath();
      ctx.ellipse(0, 6, 18, 5, 0, 0, Math.PI * 2);
      ctx.fill();

      // SNAKE [3] dynamic speed-streak lines behind charging spearmen!
      if (isSnake) {
        ctx.strokeStyle = 'rgba(247, 240, 223, 0.42)';
        ctx.lineWidth = 1.6;
        ctx.beginPath();
        ctx.moveTo(-16, -40);
        ctx.lineTo(-34, -40);
        ctx.moveTo(-14, -24);
        ctx.lineTo(-28, -24);
        ctx.stroke();
      }

      // Offset bone-white woodcut outline so Allies read instantly apart from dark enemies!
      ctx.fillStyle = PALETTE.paper;
      ctx.fillRect(-12, -50, 22, 48);

      // Steel-gray armored footman body (leans forward aggressively in SNAKE charge!)
      ctx.save();
      if (isSnake) ctx.rotate(0.18);
      ctx.fillStyle = a.hitFlash > 0 ? PALETTE.vermilion : a.state === 'ENGAGED' ? '#3B2825' : PALETTE.iron;
      ctx.fillRect(-9, -46, 18, 30);
      ctx.fillRect(-8 - walk * 0.5, -16, 6, 20);
      ctx.fillRect(2 + walk * 0.5, -16, 6, 20);
      ctx.beginPath();
      ctx.moveTo(-12, -47);
      ctx.lineTo(0, -61);
      ctx.lineTo(12, -47);
      ctx.closePath();
      ctx.fill();

      const shieldPush = a.clashAnim > 0 ? 7 : 0;
      if (isCircle) {
        // CIRCLE [2]: Raised outward & overhead interlocking medieval shield-ring!
        ctx.fillStyle = PALETTE.ironDark;
        ctx.strokeStyle = PALETTE.blade;
        ctx.lineWidth = 2.2;
        ctx.fillRect(-14, -67, 32, 9);
        ctx.strokeRect(-14, -67, 32, 9);
        ctx.fillRect(10 + shieldPush, -50, 11, 38);
        ctx.strokeRect(10 + shieldPush, -50, 11, 38);
        // Short spear protruding out of shield ring
        ctx.strokeStyle = PALETTE.blade;
        ctx.lineWidth = 2.4;
        ctx.beginPath();
        ctx.moveTo(-2, -32);
        ctx.lineTo(36 + shieldPush * 1.5, -34);
        ctx.stroke();
      } else if (isSnake) {
        // SNAKE [3]: Lowered buckler, LONG horizontal couched lance for 7-in-7-out charge!
        ctx.fillStyle = PALETTE.ink;
        ctx.strokeStyle = PALETTE.vermilionBright;
        ctx.lineWidth = 1.6;
        ctx.fillRect(-2, -30, 11, 18);
        ctx.strokeRect(-2, -30, 11, 18);
        // Gleaming horizontal charge spear + crimson tassel
        ctx.strokeStyle = PALETTE.blade;
        ctx.lineWidth = 2.8;
        ctx.beginPath();
        ctx.moveTo(-14, -31);
        ctx.lineTo(44 + shieldPush * 2, -31);
        ctx.stroke();
        ctx.fillStyle = PALETTE.vermilionBright;
        ctx.beginPath();
        ctx.moveTo(44 + shieldPush * 2, -35);
        ctx.lineTo(54 + shieldPush * 2, -31);
        ctx.lineTo(44 + shieldPush * 2, -27);
        ctx.closePath();
        ctx.fill();
      } else {
        // ESCORT [1] / HOLDING / ENGAGED standard shield + spear
        ctx.fillStyle = a.hp <= 1.2 ? PALETTE.vermilion : PALETTE.ink;
        ctx.strokeStyle = PALETTE.blade;
        ctx.lineWidth = 1.8;
        ctx.fillRect(8 + shieldPush, -44, 10, 34);
        ctx.strokeRect(8 + shieldPush, -44, 10, 34);
        ctx.strokeStyle = PALETTE.blade;
        ctx.lineWidth = 2.4;
        ctx.beginPath();
        ctx.moveTo(-6, -26);
        ctx.lineTo(34 + shieldPush * 1.5, -32);
        ctx.stroke();
      }
      ctx.restore();

      ctx.restore();

      // Visible 4-notch Shield Integrity pips + Engaged Warning when entangled by enemies!
      if (a.state === 'HOLDING' || a.state === 'ENGAGED' || a.hp < a.maxHp) {
        const startX = x - (a.maxHp * 8) * 0.5;
        for (let h = 0; h < a.maxHp; h++) {
          ctx.fillStyle = h < Math.ceil(a.hp) ? (a.hp <= 1.5 ? PALETTE.vermilionBright : PALETTE.blade) : 'rgba(23,21,18,0.7)';
          ctx.strokeStyle = PALETTE.ink;
          ctx.lineWidth = 1;
          ctx.fillRect(startX + h * 8, gY - 76, 6, 5);
          ctx.strokeRect(startX + h * 8, gY - 76, 6, 5);
        }
      }
      if (a.state === 'ENGAGED') {
        // Pure visual crossed-blades clash icon above helm (zero text!)
        ctx.save();
        ctx.translate(x, gY - 88);
        ctx.strokeStyle = PALETTE.vermilionBright;
        ctx.lineWidth = 2.4;
        ctx.beginPath();
        ctx.moveTo(-7, -7);
        ctx.lineTo(7, 7);
        ctx.moveTo(7, -7);
        ctx.lineTo(-7, 7);
        ctx.stroke();
        ctx.restore();
      }
    }

    // --- Layer 1.5: Dead-Cells-Giant Style Background Colossus (Looms BEHIND Broken Bridge Parapet!) ---
    function drawBackgroundGiantBoss(engine) {
      const boss = engine.getBoss();
      if (!boss || !boss.alive || !engine.bossActive) return;

      const gY = getGroundY();
      const parapetY = gY - 200;
      const sx = wxToSx(boss.x, engine.cameraX);
      const t = engine.runElapsedSec;
      const rise = boss.riseProgress || 1;
      const breath = Math.sin(t * 2.2) * 5;
      const baseY = parapetY + 35 + (1 - rise) * 260 + breath;

      ctx.save();
      ctx.translate(sx, baseY);

      // Subtle eerie crimson forge glow behind Giant's silhouette
      const glow = ctx.createRadialGradient(0, -140, 20, 0, -140, 220);
      glow.addColorStop(0, 'rgba(220, 48, 38, 0.34)');
      glow.addColorStop(1, 'rgba(220, 48, 38, 0)');
      ctx.fillStyle = glow;
      ctx.beginPath();
      ctx.arc(0, -140, 220, 0, Math.PI * 2);
      ctx.fill();

      const bodyFill = boss.hitFlash > 0 ? PALETTE.blade : '#161413';

      // Colossal armored shoulders & iron forge-chest looming behind the castle wall!
      ctx.fillStyle = bodyFill;
      ctx.strokeStyle = PALETTE.ironLight;
      ctx.lineWidth = 2.4;
      ctx.beginPath();
      ctx.moveTo(-160, 40);
      ctx.lineTo(-148, -110);
      ctx.lineTo(-92, -162);
      ctx.lineTo(92, -162);
      ctx.lineTo(148, -110);
      ctx.lineTo(160, 40);
      ctx.closePath();
      ctx.fill();
      ctx.stroke();

      // Massive spiked pauldrons
      ctx.fillStyle = '#24272D';
      ctx.strokeStyle = PALETTE.vermilion;
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.moveTo(-170, -70);
      ctx.lineTo(-152, -148);
      ctx.lineTo(-92, -152);
      ctx.lineTo(-98, -78);
      ctx.closePath();
      ctx.fill();
      ctx.stroke();

      ctx.beginPath();
      ctx.moveTo(170, -70);
      ctx.lineTo(152, -148);
      ctx.lineTo(92, -152);
      ctx.lineTo(98, -78);
      ctx.closePath();
      ctx.fill();
      ctx.stroke();

      // Glowing molten furnace rib-core on Giant's chest
      ctx.fillStyle = PALETTE.ember;
      for (let r = 0; r < 3; r++) {
        const rw = 64 - r * 14;
        ctx.fillRect(-rw * 0.5, -112 + r * 22, rw, 8);
      }

      // Colossal Horned Iron-Forge Helm
      ctx.fillStyle = bodyFill;
      ctx.strokeStyle = PALETTE.blade;
      ctx.lineWidth = 2.4;
      ctx.beginPath();
      ctx.moveTo(-54, -156);
      ctx.lineTo(-64, -228);
      ctx.lineTo(-40, -278); // Left horn
      ctx.lineTo(-22, -234);
      ctx.lineTo(0, -244);
      ctx.lineTo(22, -234);
      ctx.lineTo(40, -278); // Right horn
      ctx.lineTo(64, -228);
      ctx.lineTo(54, -156);
      ctx.closePath();
      ctx.fill();
      ctx.stroke();

      // Blazing crimson furnace eyes (track the Siege Ram!)
      ctx.fillStyle = PALETTE.vermilionBright;
      ctx.fillRect(-34, -206, 22, 9);
      ctx.fillRect(12, -206, 22, 9);
      ctx.fillStyle = PALETTE.blade;
      ctx.fillRect(-28, -204, 10, 4);
      ctx.fillRect(18, -204, 10, 4);
      ctx.restore();
    }

    function drawGiantHandsAndMeteors(engine) {
      const gY = getGroundY();
      const camX = engine.cameraX;
      const t = engine.runElapsedSec;

      // 1. Falling Chasm Fire-Meteors + Crisp Ground Impact Circles!
      for (let i = 0; i < engine.meteors.length; i++) {
        const m = engine.meteors[i];
        const msx = wxToSx(m.x, camX);
        if (msx < -120 || msx > width + 120) continue;
        ctx.save();
        // Ground danger circle on cobblestones
        ctx.fillStyle = 'rgba(220, 48, 38, 0.22)';
        ctx.strokeStyle = PALETTE.vermilionBright;
        ctx.lineWidth = 2;
        ctx.setLineDash([6, 4]);
        ctx.beginPath();
        ctx.ellipse(msx, gY + 6, 48, 10, 0, 0, Math.PI * 2);
        ctx.fill();
        ctx.stroke();
        ctx.setLineDash([]);

        if (m.warnTimer <= 0) {
          const msy = gY + m.y;
          // Blazing meteor tail + carved iron-ember boulder
          ctx.strokeStyle = PALETTE.ember;
          ctx.lineWidth = 10;
          ctx.beginPath();
          ctx.moveTo(msx, msy - 46);
          ctx.lineTo(msx, msy);
          ctx.stroke();
          ctx.fillStyle = PALETTE.ink;
          ctx.strokeStyle = PALETTE.blade;
          ctx.lineWidth = 2.4;
          ctx.beginPath();
          ctx.arc(msx, msy, 17, 0, Math.PI * 2);
          ctx.fill();
          ctx.stroke();
          ctx.fillStyle = PALETTE.vermilionBright;
          ctx.beginPath();
          ctx.arc(msx, msy, 8, 0, Math.PI * 2);
          ctx.fill();
        }
        ctx.restore();
      }

      // 2. Giant's Two Foreground Articulated Hands!
      const boss = engine.getBoss();
      if (!boss || !boss.alive || !engine.bossActive) return;

      const lf = boss.leftFist;
      const rh = boss.rightHand;

      // A. Left Giant Iron Fist (Target Zone + Articulated Shoulder Chain + Slamming Gauntlet!)
      const bossSx = wxToSx(boss.x, camX);
      const shoulderY = gY - 275;
      if (lf) {
        const lfx = wxToSx(lf.x, camX);
        const lfy = gY + lf.y;

        if (lf.state === 'TRACKING' || lf.state === 'GLINT') {
          const tx = wxToSx(lf.targetX, camX);
          ctx.save();
          ctx.fillStyle = lf.state === 'GLINT' ? 'rgba(220, 48, 38, 0.32)' : 'rgba(220, 48, 38, 0.16)';
          ctx.strokeStyle = lf.state === 'GLINT' ? PALETTE.blade : PALETTE.vermilionBright;
          ctx.lineWidth = lf.state === 'GLINT' ? 2.6 : 1.8;
          ctx.setLineDash([8, 5]);
          ctx.fillRect(tx - 66, gY - 10, 132, 26);
          ctx.strokeRect(tx - 66, gY - 10, 132, 26);
          ctx.beginPath();
          ctx.moveTo(tx, lfy + 30);
          ctx.lineTo(tx, gY + 2);
          ctx.stroke();
          ctx.restore();
        }

        // Articulated heavy forge-arm linking Giant's left shoulder to Left Fist!
        ctx.save();
        ctx.strokeStyle = '#1C1E23';
        ctx.lineWidth = 22;
        ctx.lineCap = 'round';
        ctx.beginPath();
        ctx.moveTo(bossSx - 125, shoulderY);
        ctx.quadraticCurveTo((bossSx - 125 + lfx) * 0.5 - 24, Math.min(shoulderY, lfy) - 18, lfx, lfy - 16);
        ctx.stroke();
        ctx.strokeStyle = PALETTE.ironLight;
        ctx.lineWidth = 2.4;
        ctx.setLineDash([10, 8]);
        ctx.stroke();
        ctx.restore();

        ctx.save();
        ctx.translate(lfx, lfy);
        if (lf.state === 'STUCK_VULNERABLE') {
          const pulse = 52 + Math.sin(t * 18) * 5;
          ctx.strokeStyle = PALETTE.vermilionBright;
          ctx.lineWidth = 3;
          ctx.setLineDash([7, 5]);
          ctx.beginPath();
          ctx.arc(0, 0, pulse, 0, Math.PI * 2);
          ctx.stroke();
          ctx.setLineDash([]);
        }
        // Colossal Riveted Iron Fist Gauntlet
        ctx.fillStyle = lf.hitFlash > 0 ? PALETTE.blade : lf.state === 'STUCK_VULNERABLE' ? PALETTE.ironDark : PALETTE.ink;
        ctx.strokeStyle = lf.state === 'GLINT' || lf.state === 'STUCK_VULNERABLE' ? PALETTE.vermilionBright : PALETTE.blade;
        ctx.lineWidth = 2.8;
        ctx.fillRect(-38, -28, 76, 56);
        ctx.strokeRect(-38, -28, 76, 56);
        // Glowing iron knuckle plates
        ctx.fillStyle = lf.state === 'GLINT' ? PALETTE.blade : PALETTE.ember;
        for (let k = -26; k <= 26; k += 17) {
          ctx.fillRect(k - 5, 16, 10, 10);
        }
        if (lf.state === 'GLINT') {
          drawFourPointGlint(0, 22, 42, PALETTE.blade, PALETTE.vermilionBright);
        }
        ctx.restore();
      }

      // B. Right Giant Brazier Hand (Articulated Shoulder Arm + Fire-Oil Barrel!)
      if (rh) {
        const rhx = wxToSx(rh.x, camX);
        const rhy = gY + rh.y;
        ctx.save();
        ctx.strokeStyle = '#1C1E23';
        ctx.lineWidth = 20;
        ctx.lineCap = 'round';
        ctx.beginPath();
        ctx.moveTo(bossSx + 125, shoulderY);
        ctx.quadraticCurveTo((bossSx + 125 + rhx) * 0.5 + 20, Math.min(shoulderY, rhy) - 16, rhx, rhy - 12);
        ctx.stroke();
        ctx.strokeStyle = PALETTE.ironLight;
        ctx.lineWidth = 2.2;
        ctx.setLineDash([10, 8]);
        ctx.stroke();
        ctx.restore();

        ctx.save();
        ctx.translate(rhx, rhy);
        ctx.fillStyle = PALETTE.ink;
        ctx.strokeStyle = rh.state === 'IDLE' ? PALETTE.ironLight : PALETTE.ember;
        ctx.lineWidth = 2.6;
        ctx.fillRect(-34, -24, 68, 48);
        ctx.strokeRect(-34, -24, 68, 48);

        if (rh.state === 'LOB_WINDUP') {
          ctx.fillStyle = PALETTE.strawLight;
          ctx.strokeStyle = PALETTE.ink;
          ctx.lineWidth = 2;
          ctx.fillRect(-16, -54, 32, 34);
          ctx.strokeRect(-16, -54, 32, 34);
          ctx.fillStyle = PALETTE.ember;
          ctx.beginPath();
          ctx.moveTo(-10, -54);
          ctx.lineTo(0, -76 - Math.sin(t * 24) * 4);
          ctx.lineTo(10, -54);
          ctx.closePath();
          ctx.fill();
        } else if (rh.state === 'SPIKE_WINDUP') {
          // Holding red-hot Iron Road-Wedge Spike ready to hurl in front of Siege Ram!
          ctx.fillStyle = '#262A30';
          ctx.strokeStyle = PALETTE.vermilionBright;
          ctx.lineWidth = 2.4;
          ctx.beginPath();
          ctx.moveTo(-14, -18);
          ctx.lineTo(0, -74);
          ctx.lineTo(14, -18);
          ctx.closePath();
          ctx.fill();
          ctx.stroke();
          drawFourPointGlint(0, -52, 16, PALETTE.blade, PALETTE.ember);
        }
        ctx.restore();
      }
    }

    function drawEnemy(x, y, e, engine) {
      if (e.type === ENEMY_TYPE.SIEGE_BREAKER) return; // Rendered as Dead-Cells-Giant Background Colossus + Foreground Hands!

      const dir = e.facing >= 0 ? 1 : -1;
      const walk = e.state === 'CHASE' || e.type === ENEMY_TYPE.PURSUER ? Math.sin(e.walkPhase) * 6 : 0;
      const sc = e.type === ENEMY_TYPE.SHIELD_KNIGHT ? 1.14 : 1.04;

      // Archer aiming sightline points accurately to Player, Soldier, OR Act-3 Ram!
      if (e.type === ENEMY_TYPE.ARCHER && e.state === 'WINDUP') {
        const tx = wxToSx(e.aimTargetX, engine.cameraX);
        const ty = getGroundY() + (e.aimTargetY || -34);
        ctx.save();
        ctx.strokeStyle = e.stateTimer < 0.25 ? PALETTE.blade : engine.getAct().fireArrows ? PALETTE.ember : PALETTE.vermilionBright;
        ctx.lineWidth = e.stateTimer < 0.25 ? 2.4 : 1.5;
        ctx.setLineDash([7, 5]);
        ctx.beginPath();
        ctx.moveTo(x + dir * 12, y - 28);
        ctx.lineTo(tx, ty);
        ctx.stroke();
        ctx.restore();
      }

      ctx.save();
      ctx.translate(x, y);
      ctx.scale(dir * sc, sc);

      if (e.type !== ENEMY_TYPE.ARCHER) {
        ctx.fillStyle = 'rgba(13, 12, 10, 0.42)';
        ctx.beginPath();
        ctx.ellipse(0, 6, 20, 5.5, 0, 0, Math.PI * 2);
        ctx.fill();
      }

      const bodyFill = e.hitFlash > 0 ? PALETTE.blade : e.state === 'STUNNED' ? PALETTE.iron : PALETTE.ink;

      // SABOTEUR: Hunched frantic sapper carrying a flaming tar-oil barrel!
      if (e.type === ENEMY_TYPE.SABOTEUR) {
        ctx.fillStyle = bodyFill;
        const sWalk = Math.sin(e.walkPhase) * 8;
        ctx.fillRect(-8 - sWalk * 0.5, -16, 6, 21);
        ctx.fillRect(2 + sWalk * 0.5, -16, 6, 21);
        ctx.fillRect(-10, -40, 20, 26);
        ctx.beginPath();
        ctx.arc(6, -45, 7, 0, Math.PI * 2);
        ctx.fill();
        // Flaming oil cask strapped on back!
        ctx.fillStyle = PALETTE.strawLight;
        ctx.strokeStyle = PALETTE.ink;
        ctx.lineWidth = 2;
        ctx.fillRect(-20, -52, 18, 24);
        ctx.strokeRect(-20, -52, 18, 24);
        // Brighter blazing fuse flame atop oil cask (reads immediately without floating text!)
        const sf = Math.sin(engine.runElapsedSec * 26) * 5;
        ctx.fillStyle = PALETTE.vermilionBright;
        ctx.beginPath();
        ctx.moveTo(-21, -52);
        ctx.lineTo(-11, -80 - sf);
        ctx.lineTo(-1, -52);
        ctx.closePath();
        ctx.fill();
        ctx.fillStyle = PALETTE.blade;
        ctx.beginPath();
        ctx.arc(-11, -58, 5, 0, Math.PI * 2);
        ctx.fill();
        ctx.restore();
        return;
      }

      if (e.type === ENEMY_TYPE.ARCHER) {
        // Parapet hooded crossbowman
        ctx.fillStyle = bodyFill;
        ctx.beginPath();
        ctx.arc(0, -40, 8, 0, Math.PI * 2);
        ctx.fill();
        ctx.fillRect(-8, -32, 16, 30);
        // Crossbow stock
        ctx.strokeStyle = PALETTE.strawLight;
        ctx.lineWidth = 3.5;
        ctx.beginPath();
        ctx.moveTo(-2, -26);
        ctx.lineTo(22, -16);
        ctx.stroke();
        if (e.state === 'WINDUP' && e.stateTimer < 0.26) {
          drawFourPointGlint(20, -17, 16, PALETTE.blade, PALETTE.vermilionBright);
        }
        ctx.restore();
        return;
      }

      // Legs
      ctx.fillStyle = bodyFill;
      ctx.fillRect(-9 - walk * 0.5, -18, 7, 23);
      ctx.fillRect(3 + walk * 0.5, -18, 7, 23);

      // Torso / surcoat
      if (e.type === ENEMY_TYPE.ASSASSIN) {
        // Crouched sleek dark-fog assassin silhouette
        ctx.beginPath();
        ctx.moveTo(-12, -38);
        ctx.lineTo(14, -32);
        ctx.lineTo(10, -14);
        ctx.lineTo(-10, -14);
        ctx.closePath();
        ctx.fill();
        // Pointed hood
        ctx.beginPath();
        ctx.moveTo(-12, -38);
        ctx.lineTo(4, -52);
        ctx.lineTo(14, -38);
        ctx.closePath();
        ctx.fill();
      } else {
        ctx.fillRect(-11, -48, 22, 32);
        // Great-helm / horned helm
        ctx.beginPath();
        ctx.moveTo(-10, -48);
        ctx.lineTo(-11, -64);
        ctx.lineTo(-4, -71);
        ctx.lineTo(0, -62);
        ctx.lineTo(5, -71);
        ctx.lineTo(11, -64);
        ctx.lineTo(10, -48);
        ctx.closePath();
        ctx.fill();
      }

      // Glowing visor eye slit
      ctx.fillStyle = e.state === 'GLINT' || e.state === 'STRIKE' ? PALETTE.vermilionBright : PALETTE.blade;
      ctx.fillRect(2, e.type === ENEMY_TYPE.ASSASSIN ? -42 : -57, 7, 2.5);

      // TOWER SHIELD for Shield Knight (unmistakable visual signifier: cannot slash from front!)
      if (e.type === ENEMY_TYPE.SHIELD_KNIGHT && !e.shieldBroken) {
        const bashPush = e.state === 'WINDUP' ? -4 : e.state === 'STRIKE' ? 14 : 0;
        ctx.fillStyle = PALETTE.ironDark;
        ctx.strokeStyle = e.state === 'GLINT' ? PALETTE.vermilionBright : PALETTE.blade;
        ctx.lineWidth = e.state === 'GLINT' ? 3 : 2;
        ctx.fillRect(10 + bashPush, -54, 13, 52);
        ctx.strokeRect(10 + bashPush, -54, 13, 52);
        // Iron shield boss studs
        ctx.fillStyle = PALETTE.blade;
        ctx.fillRect(15 + bashPush, -32, 4, 8);
      }

      // Weapons + Dynamic Attack Pose + PURE KATANA-ZERO GLINT (NO TEXT BOX!)
      let wAngle = 0.25;
      if (e.state === 'WINDUP') wAngle = -1.35;
      else if (e.state === 'GLINT') wAngle = -1.55;
      else if (e.state === 'STRIKE') wAngle = 1.05;

      ctx.save();
      ctx.translate(4, -34);
      ctx.rotate(wAngle);
      if (e.type === ENEMY_TYPE.ASSASSIN) {
        // Curved crimson-edged dagger
        ctx.strokeStyle = PALETTE.blade;
        ctx.lineWidth = 3;
        ctx.beginPath();
        ctx.moveTo(0, 0);
        ctx.lineTo(30, -10);
        ctx.stroke();
      } else {
        // Long Halberd / Greatsword / Pursuer Spear
        ctx.strokeStyle = PALETTE.ink;
        ctx.lineWidth = 3.8;
        ctx.beginPath();
        ctx.moveTo(-14, 12);
        ctx.lineTo(48, -26);
        ctx.stroke();
        ctx.fillStyle = e.state === 'GLINT' ? PALETTE.blade : PALETTE.ironLight;
        ctx.beginPath();
        ctx.moveTo(46, -24);
        ctx.lineTo(58, -32);
        ctx.lineTo(50, -10);
        ctx.lineTo(36, -16);
        ctx.closePath();
        ctx.fill();
      }

      // PURE DIEGETIC KATANA-ZERO 4-POINT WEAPON GLINT (signals exact deflect timing!)
      if (e.state === 'GLINT') {
        const gDist = e.type === ENEMY_TYPE.ASSASSIN ? 28 : 50;
        const gYPos = e.type === ENEMY_TYPE.ASSASSIN ? -10 : -26;
        drawFourPointGlint(gDist, gYPos, 26, PALETTE.blade, PALETTE.vermilionBright);
      }
      ctx.restore();

      ctx.restore();
    }

    // --- Layer 4: Dynamic Torchlight Fog-of-War Mask (REAL VISUAL CONTRAST BETWEEN LIT & DARK!) ---
    function drawDynamicTorchFog(engine) {
      const fw = fogCanvas.width;
      const fh = fogCanvas.height;
      const sxScale = fw / width;
      const syScale = fh / height;
      const gY = getGroundY();
      const camX = engine.cameraX;
      const mod = engine.getModifier();
      const t = engine.runElapsedSec;

      fogCtx.globalCompositeOperation = 'source-over';
      fogCtx.clearRect(0, 0, fw, fh);

      // Moonlit Slate-Ink Dark Mode (atmospheric & readable!) vs Warm Torch Contrast
      fogCtx.fillStyle = engine.torchLit ? 'rgba(12, 11, 10, 0.68)' : 'rgba(13, 18, 26, 0.72)';
      fogCtx.fillRect(0, 0, fw, fh);

      // Carve light zones using destination-out
      fogCtx.globalCompositeOperation = 'destination-out';

      function punchLight(screenX, screenY, radius) {
        const lx = screenX * sxScale;
        const ly = screenY * syScale;
        const lr = radius * sxScale;
        const grad = fogCtx.createRadialGradient(lx, ly, lr * 0.12, lx, ly, lr);
        grad.addColorStop(0, 'rgba(0,0,0,1)');
        grad.addColorStop(0.62, 'rgba(0,0,0,0.88)');
        grad.addColorStop(1, 'rgba(0,0,0,0)');
        fogCtx.fillStyle = grad;
        fogCtx.beginPath();
        fogCtx.arc(lx, ly, lr, 0, Math.PI * 2);
        fogCtx.fill();
      }

      const pSx = wxToSx(engine.player.x, camX);
      const pSy = gY - 46;
      const flick = Math.sin(t * 17) * 14;

      if (engine.torchLit) {
        // BIG aimed directional torch light cutting far down the road!
        const aimDir = engine.player.aimDir || engine.player.facing;
        const baseR = (TUNING.torchLitRadius + flick) * mod.fogRadiusMult;
        punchLight(pSx, pSy, baseR * 0.65);
        punchLight(pSx + aimDir * 210, pSy - 30, baseR * 0.85);
        // Blazing Siege Ram bow brazier casts huge light pool!
        if (engine.ram.captured) {
          punchLight(wxToSx(engine.ram.x + 50, camX), gY - 68, 340 + flick);
        }
      } else {
        // TIGHT dark-stealth lantern halo — forces real torch-flash scouting!
        const darkR = TUNING.torchDarkRadius * mod.fogRadiusMult;
        punchLight(pSx, pSy, darkR);
        if (engine.ram.captured) {
          punchLight(wxToSx(engine.ram.x, camX), gY - 36, 130);
        }
      }

      // Holding & Engaged soldiers emit a steel-ember halo so you can see them fighting behind you!
      for (let i = 0; i < engine.allies.length; i++) {
        const a = engine.allies[i];
        if (a.state === 'HOLDING' || a.state === 'ENGAGED') {
          punchLight(wxToSx(a.x, camX), gY - 36, 135);
        }
      }

      // Enemy weapon GLINTS, Archers aiming, flaming SABOTEURS, GIANT BOSS glow & limbs, barrels, meteors!
      for (let i = 0; i < engine.enemies.length; i++) {
        const e = engine.enemies[i];
        if (!e.alive) continue;
        const esx = wxToSx(e.x, camX);
        if (e.type === ENEMY_TYPE.SIEGE_BREAKER && engine.bossActive) {
          punchLight(esx, gY - 290, 320);
          if (e.leftFist) punchLight(wxToSx(e.leftFist.x, camX), gY + e.leftFist.y, 175);
          if (e.rightHand) punchLight(wxToSx(e.rightHand.x, camX), gY + e.rightHand.y, 160);
          continue;
        }
        if (esx < -220 || esx > width + 220) continue;
        if (e.type === ENEMY_TYPE.SABOTEUR) {
          punchLight(esx, gY - 48, 155);
        } else if (e.state === 'GLINT' || (e.type === ENEMY_TYPE.ARCHER && e.state === 'WINDUP')) {
          punchLight(esx, gY + e.yOffset - 38, 120);
        } else if (!e.alerted && !engine.torchLit && e.type !== ENEMY_TYPE.PURSUER) {
          const dir = e.facing >= 0 ? 1 : -1;
          if (e.type === ENEMY_TYPE.ARCHER) {
            punchLight(esx + dir * 24, gY + e.yOffset - 22, 68);
          } else {
            punchLight(esx + dir * 52, gY - 36, 78);
          }
        }
      }
      for (let i = 0; i < engine.oilBarrels.length; i++) {
        const b = engine.oilBarrels[i];
        punchLight(wxToSx(b.x, camX), gY + b.y, 140);
      }
      for (let i = 0; i < engine.meteors.length; i++) {
        const m = engine.meteors[i];
        punchLight(wxToSx(m.x, camX), gY - 12, 110);
      }
      for (let i = 0; i < engine.tarPools.length; i++) {
        punchLight(wxToSx(engine.tarPools[i].x, camX), gY - 6, 120);
      }
      for (let i = 0; i < engine.ironSpikes.length; i++) {
        const sp = engine.ironSpikes[i];
        punchLight(wxToSx(sp.x, camX), gY + sp.y - 26, 125);
      }

      // Composite dynamic fog mask onto main screen!
      ctx.save();
      ctx.drawImage(fogCanvas, 0, 0, width, height);

      // Subtle warm golden-bone rim wash around active blazing torch
      if (engine.torchLit && engine.player.alive) {
        const g = ctx.createRadialGradient(pSx + engine.player.aimDir * 80, pSy - 10, 10, pSx + engine.player.aimDir * 80, pSy - 10, 340);
        g.addColorStop(0, 'rgba(247, 240, 223, 0.14)');
        g.addColorStop(1, 'rgba(247, 240, 223, 0)');
        ctx.fillStyle = g;
        ctx.fillRect(0, 0, width, height);
      }
      ctx.restore();
    }

    // --- Layer 4.5: Tactical Vision Cones, Alert '!' Pops & Thronefall Formation / Command Rings ---
    function drawTacticalOverlaysOverFog(engine) {
      const gY = getGroundY();
      const camX = engine.cameraX;
      const t = engine.runElapsedSec;

      // 1. Directional Enemy Vision Cones (crystal-clear in Dark Mode so players can read blind spots & backstab!)
      for (let i = 0; i < engine.enemies.length; i++) {
        const e = engine.enemies[i];
        if (!e.alive || e.type === ENEMY_TYPE.SABOTEUR || e.type === ENEMY_TYPE.PURSUER || e.type === ENEMY_TYPE.SIEGE_BREAKER) continue;
        const sx = wxToSx(e.x, camX);
        if (sx < -240 || sx > width + 240) continue;

        const dir = e.facing >= 0 ? 1 : -1;

        if (!e.alerted) {
          const rawVr = engine._getEnemyVisionRange(e);
          const vr = engine.torchLit ? Math.min(220, rawVr) : rawVr;
          const baseAlpha = engine.torchLit ? 0.14 : 0.34;
          const ey = gY + e.yOffset;

          ctx.save();
          if (e.type === ENEMY_TYPE.ARCHER) {
            // Downward angled watch cone from parapet battlement to road below!
            const startX = sx + dir * 10;
            const startY = ey - 28;
            const nearX = sx + dir * 24;
            const farX = sx + dir * vr;
            const grad = ctx.createLinearGradient(startX, startY, farX, gY);
            grad.addColorStop(0, `rgba(220, 48, 38, ${baseAlpha})`);
            grad.addColorStop(1, 'rgba(220, 48, 38, 0.04)');
            ctx.fillStyle = grad;
            ctx.beginPath();
            ctx.moveTo(startX, startY);
            ctx.lineTo(farX, gY + 8);
            ctx.lineTo(nearX, gY + 8);
            ctx.closePath();
            ctx.fill();

            ctx.strokeStyle = `rgba(247, 240, 223, ${engine.torchLit ? 0.2 : 0.48})`;
            ctx.lineWidth = 1.25;
            ctx.setLineDash([6, 5]);
            ctx.beginPath();
            ctx.moveTo(startX, startY);
            ctx.lineTo(farX, gY + 8);
            ctx.moveTo(startX, startY);
            ctx.lineTo(nearX, gY + 8);
            ctx.stroke();
          } else {
            // Ground sentry horizontal wedge cone extending exact vision range in facing direction!
            const eyeX = sx + dir * 10;
            const eyeY = ey - 54;
            const farX = sx + dir * vr;
            const grad = ctx.createLinearGradient(eyeX, eyeY, farX, eyeY);
            grad.addColorStop(0, `rgba(220, 48, 38, ${baseAlpha + 0.05})`);
            grad.addColorStop(0.75, `rgba(220, 48, 38, ${baseAlpha * 0.45})`);
            grad.addColorStop(1, 'rgba(220, 48, 38, 0.02)');
            ctx.fillStyle = grad;
            ctx.beginPath();
            ctx.moveTo(eyeX, eyeY);
            ctx.lineTo(farX, gY - 88);
            ctx.lineTo(farX, gY + 12);
            ctx.closePath();
            ctx.fill();

            // Crisp thin dashed boundary + ground sight-edge tick!
            ctx.strokeStyle = `rgba(247, 240, 223, ${engine.torchLit ? 0.22 : 0.56})`;
            ctx.lineWidth = 1.3;
            ctx.setLineDash([6, 5]);
            ctx.beginPath();
            ctx.moveTo(eyeX, eyeY);
            ctx.lineTo(farX, gY - 88);
            ctx.moveTo(eyeX, eyeY);
            ctx.lineTo(farX, gY + 12);
            ctx.moveTo(farX, gY - 82);
            ctx.lineTo(farX, gY + 12);
            ctx.stroke();

            // Faint visor glint in dark so unalerted sentry facing is unmistakable!
            if (!engine.torchLit) {
              ctx.setLineDash([]);
              ctx.fillStyle = PALETTE.ember;
              ctx.fillRect(sx + dir * 3, eyeY - 2, 5, 2.5);
            }
          }
          ctx.restore();
        }

        // 2. Crisp Carved Vermilion '!' Alert Pop when sentry spots you!
        if (e.alertPopTimer > 0) {
          const frac = clamp(e.alertPopTimer / 1.0, 0, 1);
          const popScale = frac > 0.8 ? 1.45 - (1 - frac) * 2.2 : 1.0;
          const ay = gY + e.yOffset - 88 - (1 - frac) * 10;
          ctx.save();
          ctx.globalAlpha = clamp(frac * 2.2, 0, 1);
          ctx.translate(sx, ay);
          ctx.scale(popScale, popScale);
          ctx.fillStyle = PALETTE.ink;
          ctx.strokeStyle = PALETTE.vermilionBright;
          ctx.lineWidth = 2.2;
          ctx.fillRect(-13, -15, 26, 28);
          ctx.strokeRect(-13, -15, 26, 28);
          ctx.fillStyle = PALETTE.vermilionBright;
          ctx.font = '900 20px "Noto Serif SC", "Songti SC", serif';
          ctx.textAlign = 'center';
          ctx.textBaseline = 'middle';
          ctx.fillText('!', 0, 0);
          ctx.restore();
        }
      }

      // 3. Active Thronefall Formation Tactical Ground Geometry (visible even in Dark Mode!)
      if (engine.player.alive) {
        const pSx = wxToSx(engine.player.x, camX);
        const alivePushers = engine.allies.filter((a) => a.state === 'PUSHING' || a.state === 'RECALLING').length;
        ctx.save();

        // Dark stealth shadow-aura ring under player when unspotted
        if (!engine.torchLit && !engine.stealthExposed) {
          ctx.strokeStyle = 'rgba(115, 123, 132, 0.72)';
          ctx.lineWidth = 2;
          ctx.setLineDash([4, 4]);
          ctx.beginPath();
          ctx.ellipse(pSx, gY + 6, 28, 6.5, 0, 0, Math.PI * 2);
          ctx.stroke();
        }

        if (alivePushers > 0 && engine.formation === FORMATION.CIRCLE) {
          // 360° Shield Ring Tactical Circle around Player!
          const pulse = Math.sin(t * 4.2) * 3;
          ctx.strokeStyle = 'rgba(247, 240, 223, 0.56)';
          ctx.lineWidth = 1.8;
          ctx.setLineDash([7, 5]);
          ctx.beginPath();
          ctx.ellipse(pSx, gY + 6, 72 + pulse, 13, 0, 0, Math.PI * 2);
          ctx.stroke();
        } else if (alivePushers > 0 && engine.formation === FORMATION.SNAKE) {
          // One-Line Dragon Spear-Charge Chevron Trail behind Player!
          const trailDir = -engine.player.facing;
          const tailLen = Math.min(200, 48 + alivePushers * 34);
          ctx.strokeStyle = 'rgba(220, 48, 38, 0.65)';
          ctx.lineWidth = 2.4;
          ctx.setLineDash([10, 5]);
          ctx.beginPath();
          ctx.moveTo(pSx, gY + 6);
          ctx.lineTo(pSx + trailDir * tailLen, gY + 6);
          ctx.stroke();
          // Forward charge arrowhead right ahead of player
          const headX = pSx + engine.player.facing * 32;
          ctx.setLineDash([]);
          ctx.strokeStyle = PALETTE.vermilionBright;
          ctx.lineWidth = 2.2;
          ctx.beginPath();
          ctx.moveTo(headX - engine.player.facing * 10, gY + 1);
          ctx.lineTo(headX, gY + 6);
          ctx.lineTo(headX - engine.player.facing * 10, gY + 11);
          ctx.stroke();
        }
        ctx.restore();
      }

      // 4. Clean Expanding Thronefall Command Rings (pure geometric signal — zero text clutter!)
      for (let i = 0; i < engine.commandRings.length; i++) {
        const r = engine.commandRings[i];
        const rx = wxToSx(r.x, camX);
        const frac = clamp(r.life / r.maxLife, 0, 1);
        const alpha = 1 - frac * frac;
        ctx.save();
        ctx.globalAlpha = alpha;
        ctx.strokeStyle = r.color || PALETTE.blade;
        ctx.lineWidth = 2.8 * (1 - frac * 0.5);
        ctx.beginPath();
        ctx.ellipse(rx, gY + 5, Math.max(8, r.radius), Math.max(5, r.radius * 0.2), 0, 0, Math.PI * 2);
        ctx.stroke();

        ctx.strokeStyle = 'rgba(23, 21, 18, 0.7)';
        ctx.lineWidth = 1.2;
        ctx.beginPath();
        ctx.ellipse(rx, gY + 5, Math.max(4, r.radius * 0.78), Math.max(3, r.radius * 0.15), 0, 0, Math.PI * 2);
        ctx.stroke();
        ctx.restore();
      }
    }

    // --- Layer 5: Minimalist Edge Threat Icons, Active Vermilion Seal, Cinema Letterbox & Transitions ---
    function drawOverlays(engine) {
      const camX = engine.cameraX;
      const gY = getGroundY();

      // 1. Minimalist Offscreen Pursuer Danger Arrow (pure icon, zero text!)
      const closestPursuer = engine.enemies
        .filter((e) => e.alive && e.type === ENEMY_TYPE.PURSUER)
        .sort((a, b) => b.x - a.x)[0];
      if (closestPursuer && wxToSx(closestPursuer.x, camX) < 16) {
        ctx.save();
        ctx.translate(22, gY - 58);
        ctx.fillStyle = PALETTE.vermilionBright;
        ctx.strokeStyle = PALETTE.blade;
        ctx.lineWidth = 1.8;
        ctx.beginPath();
        ctx.moveTo(-10, 0);
        ctx.lineTo(8, -11);
        ctx.lineTo(8, 11);
        ctx.closePath();
        ctx.fill();
        ctx.stroke();
        ctx.restore();
      }

      // 1B. Minimalist Offscreen Saboteur Flame Chevron (pure icon, zero text!)
      const sab = engine.enemies.find((e) => e.alive && e.type === ENEMY_TYPE.SABOTEUR);
      if (sab) {
        const ssx = wxToSx(sab.x, camX);
        if (ssx < 16 || ssx > width - 16) {
          const onLeft = ssx < 16;
          ctx.save();
          ctx.translate(onLeft ? 24 : width - 24, gY - 96);
          ctx.fillStyle = PALETTE.ember;
          ctx.strokeStyle = PALETTE.vermilionBright;
          ctx.lineWidth = 2;
          ctx.beginPath();
          ctx.moveTo(0, -14);
          ctx.quadraticCurveTo(11, 2, 0, 12);
          ctx.quadraticCurveTo(-11, 2, 0, -14);
          ctx.closePath();
          ctx.fill();
          ctx.stroke();
          ctx.restore();
        }
      }

      // 2. Cinema Letterbox Bars when Theater Dialogue is open!
      if (engine.dialogue) {
        ctx.save();
        ctx.fillStyle = 'rgba(10, 9, 8, 0.82)';
        ctx.fillRect(0, 0, width, 42);
        ctx.fillRect(0, height - 146, width, 146);
        ctx.fillStyle = 'rgba(186, 37, 30, 0.45)';
        ctx.fillRect(0, 42, width, 1.5);
        ctx.fillRect(0, height - 146, width, 1.5);
        ctx.restore();
      }

      if (engine.invertFlashTimer > 0) {
        ctx.save();
        ctx.fillStyle = 'rgba(247, 240, 223, 0.24)';
        ctx.fillRect(0, 0, width, height);
        ctx.restore();
      }

      // 3. Carved Vermilion Seal Stamp (strictly compact <= 8% area, non-blocking!)
      if (engine.activeSeal && engine.phase !== SPEC.GAME_PHASE.VICTORY) {
        const s = engine.activeSeal;
        const frac = s.elapsed < 0.14 ? 1.5 - 0.5 * (s.elapsed / 0.14) : 1;
        const alpha =
          s.elapsed > s.duration + s.holdSec - 0.18
            ? clamp((s.duration + s.holdSec - s.elapsed) / 0.18, 0, 1)
            : 1;
        const cx = s.heavy ? width * 0.5 : width * 0.84;
        const cy = s.heavy ? height * 0.26 : height * 0.21;
        const box = s.heavy ? 92 : 68;
        ctx.save();
        ctx.globalAlpha = alpha;
        ctx.translate(cx, cy);
        ctx.rotate(-0.05);
        ctx.scale(frac, frac);
        ctx.fillStyle = 'rgba(232, 223, 204, 0.94)';
        ctx.fillRect(-box * 0.5 - 4, -box * 0.5 - 4, box + 8, box + 8);
        ctx.strokeStyle = PALETTE.vermilion;
        ctx.lineWidth = 4;
        ctx.strokeRect(-box * 0.5, -box * 0.5, box, box);
        ctx.lineWidth = 1.4;
        ctx.strokeRect(-box * 0.5 + 5, -box * 0.5 + 5, box - 10, box - 10);
        ctx.fillStyle = PALETTE.vermilion;
        ctx.font = `900 ${s.heavy ? 22 : 16}px "Noto Serif SC", "KaiTi", serif`;
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.fillText(s.text, 0, 1);
        if (s.subtext) {
          ctx.fillStyle = PALETTE.ink;
          ctx.fillRect(-130, box * 0.5 + 10, 260, 22);
          ctx.fillStyle = PALETTE.blade;
          ctx.font = '700 12px "Noto Serif SC", "Songti SC", serif';
          ctx.fillText(s.subtext, 0, box * 0.5 + 21);
        }
        ctx.restore();
      }

      // 4. Woodblock Cut Transition (GATE_SLIT / COLOR_SWEEP, <= 0.9s)
      if (engine.transition) {
        const tr = engine.transition;
        const p = clamp(tr.elapsed / tr.duration, 0, 1);
        const cover = p < 0.46 ? p / 0.46 : 1 - (p - 0.46) / 0.54;
        const e = cover < 0.5 ? 2 * cover * cover : 1 - Math.pow(-2 * cover + 2, 2) / 2;
        ctx.save();
        if (tr.form === 'COLOR_SWEEP') {
          const w = width * e;
          ctx.fillStyle = PALETTE.inkDeep;
          ctx.fillRect(0, 0, w, height);
          ctx.fillStyle = PALETTE.vermilionBright;
          ctx.fillRect(w - 4, 0, 4, height);
        } else {
          const h = (height * 0.5) * e;
          ctx.fillStyle = PALETTE.inkDeep;
          ctx.fillRect(0, 0, width, h);
          ctx.fillRect(0, height - h, width, h);
          ctx.fillStyle = PALETTE.vermilionBright;
          ctx.fillRect(0, h - 2, width, 2);
          ctx.fillRect(0, height - h, width, 2);
        }
        if (tr.label && e > 0.65) {
          ctx.fillStyle = PALETTE.blade;
          ctx.font = '900 28px "Noto Serif SC", "Songti SC", serif';
          ctx.textAlign = 'center';
          ctx.textBaseline = 'middle';
          ctx.fillText(`【${tr.label}】`, width * 0.5, height * 0.5);
        }
        ctx.restore();
      }
    }

    function render(engine) {
      ctx.save();
      if (engine.screenShakeTimer > 0) {
        const mag = engine.screenShakeMag * (engine.screenShakeTimer / 0.2);
        ctx.translate((Math.random() - 0.5) * mag * 2, (Math.random() - 0.5) * mag * 2);
      }

      drawSkyAndFarCastle(engine);
      drawBackgroundGiantBoss(engine);
      drawMidBattlementsAndRoad(engine);
      drawWorldEntities(engine);
      drawDynamicTorchFog(engine);
      drawTacticalOverlaysOverFog(engine);
      drawOverlays(engine);

      ctx.restore();
    }

    return {
      resize,
      render,
      screenToWorldX(screenX, engine) {
        return screenX + engine.cameraX;
      }
    };
  }

  global.createSiegeRenderer = createSiegeRenderer;
})(window);
