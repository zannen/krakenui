// OpenOrderAxisDots: a series primitive that draws each open order as a
// small dot on the price axis, close to its inner edge, so the axis labels
// stay readable. It draws nothing in the chart pane and no axis label, and
// doesn't stretch the price scale: an order priced off the visible scale is
// a small triangle at the top or bottom edge, pointing towards its price.
(function (root) {
  "use strict";

  const DOT_X = 4; // CSS px from the axis's inner edge
  const RADIUS = 3;
  const EDGE = 5; // where off-scale triangles sit, from the edge
  const BUY_COLOR = "#00e676";
  const SELL_COLOR = "#ff1744";

  class AxisDotsPaneView {
    constructor(source) {
      this.source = source;
      this.view = { draw: (target) => source.draw(target) };
    }

    renderer() {
      return this.view;
    }

    zOrder() {
      return "top";
    }
  }

  class OpenOrderAxisDots {
    constructor() {
      this.orders = [];
      this.series = null;
      this.requestUpdate = null;
      this.drawn = []; // [{x, y, order}] in CSS px on the axis
      this.views = [new AxisDotsPaneView(this)];
    }

    attached(param) {
      this.series = param.series;
      this.requestUpdate = param.requestUpdate;
    }

    detached() {
      this.series = null;
      this.requestUpdate = null;
    }

    updateAllViews() {}

    priceAxisPaneViews() {
      return this.views;
    }

    setOrders(orders) {
      this.orders = orders.filter((o) => o.price !== null);
      if (this.requestUpdate) {
        this.requestUpdate();
      }
    }

    /** Where each dot was last drawn, for hit-testing the pointer. */
    dots() {
      return this.drawn;
    }

    draw(target) {
      const drawn = [];
      const series = this.series;
      if (series) {
        target.useBitmapCoordinateSpace((scope) => {
          const ctx = scope.context;
          const hr = scope.horizontalPixelRatio;
          const vr = scope.verticalPixelRatio;
          const height = scope.mediaSize.height;
          for (const order of this.orders) {
            const y = series.priceToCoordinate(order.price);
            if (y === null) {
              continue;
            }
            ctx.fillStyle = order.side === "buy" ? BUY_COLOR : SELL_COLOR;
            ctx.beginPath();
            let at = y;
            if (y < 0) {
              at = EDGE;
              triangle(ctx, DOT_X * hr, at * vr, RADIUS * hr, -1);
            } else if (y > height) {
              at = height - EDGE;
              triangle(ctx, DOT_X * hr, at * vr, RADIUS * hr, 1);
            } else {
              ctx.arc(DOT_X * hr, y * vr, RADIUS * hr, 0, 2 * Math.PI);
            }
            ctx.fill();
            drawn.push({ x: DOT_X, y: at, order: order });
          }
        });
      }
      this.drawn = drawn;
    }
  }

  /** A small triangle centred on x, y, pointing up (-1) or down (1). */
  function triangle(ctx, x, y, size, direction) {
    ctx.moveTo(x - size, y - direction * size);
    ctx.lineTo(x + size, y - direction * size);
    ctx.lineTo(x, y + direction * size);
    ctx.closePath();
  }

  root.OpenOrderAxisDots = OpenOrderAxisDots;
})(this);
