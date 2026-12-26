// ClosedOrderOpenLines: a series primitive that draws, for each closed
// order, a horizontal dotted line from its dot leftwards to the candle the
// order was opened in (see KrakenLogic.openLines). Hidden unless switched
// on with setVisible(true).
(function (root) {
  "use strict";

  class OpenLinesPaneView {
    constructor(source) {
      this.view = { draw: (target) => source.draw(target) };
    }

    renderer() {
      return this.view;
    }
  }

  class ClosedOrderOpenLines {
    constructor() {
      this.lines = [];
      this.visible = false;
      this.chart = null;
      this.series = null;
      this.requestUpdate = null;
      this.views = [new OpenLinesPaneView(this)];
    }

    attached(param) {
      this.chart = param.chart;
      this.series = param.series;
      this.requestUpdate = param.requestUpdate;
    }

    detached() {
      this.chart = null;
      this.series = null;
      this.requestUpdate = null;
    }

    updateAllViews() {}

    paneViews() {
      return this.views;
    }

    update() {
      if (this.requestUpdate) {
        this.requestUpdate();
      }
    }

    setLines(lines) {
      this.lines = lines;
      this.update();
    }

    setVisible(visible) {
      this.visible = visible;
      this.update();
    }

    draw(target) {
      if (!this.visible || !this.series || !this.lines.length) {
        return;
      }
      const timeScale = this.chart.timeScale();
      target.useBitmapCoordinateSpace((scope) => {
        const ctx = scope.context;
        const hr = scope.horizontalPixelRatio;
        const vr = scope.verticalPixelRatio;
        ctx.save();
        ctx.lineWidth = Math.max(1, Math.floor(vr));
        ctx.setLineDash([2 * hr, 3 * hr]);
        for (const line of this.lines) {
          const y = this.series.priceToCoordinate(line.price);
          const x1 = timeScale.timeToCoordinate(line.closeTime);
          const x0 =
            line.openTime === null ? 0 : timeScale.timeToCoordinate(line.openTime);
          if (y === null || x1 === null || x0 === null) {
            continue;
          }
          // centre the 1px line on a device pixel so it stays crisp
          const py = Math.round(y * vr) + 0.5;
          ctx.strokeStyle = line.color;
          ctx.beginPath();
          ctx.moveTo(Math.round(x0 * hr), py);
          ctx.lineTo(Math.round(x1 * hr), py);
          ctx.stroke();
        }
        ctx.restore();
      });
    }
  }

  root.ClosedOrderOpenLines = ClosedOrderOpenLines;
})(this);
