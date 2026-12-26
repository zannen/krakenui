import js from "@eslint/js";
import globals from "globals";

export default [
  { ignores: ["app/static/vendor/**"] },
  js.configs.recommended,
  {
    files: ["app/static/*.js"],
    languageOptions: {
      ecmaVersion: "latest",
      // classic <script> tags: top-level names are shared between the files of a page
      sourceType: "script",
      globals: {
        ...globals.browser,
        LightweightCharts: "readonly",
        module: "readonly",
      },
    },
  },
  {
    // logic.js, axis-dots.js and open-lines.js run first and define these for app.js
    files: ["app/static/app.js"],
    languageOptions: {
      globals: {
        KrakenLogic: "readonly",
        OpenOrderAxisDots: "readonly",
        ClosedOrderOpenLines: "readonly",
      },
    },
  },
  {
    files: ["tests/js/**/*.js"],
    languageOptions: {
      ecmaVersion: "latest",
      sourceType: "commonjs",
      globals: globals.node,
    },
  },
];
