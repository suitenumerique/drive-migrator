/** Leave the app for `url`, e.g. a login page. A module of its own so
 * tests can mock it: jsdom does not let them replace window.location. */
export const redirectTo = (url: string) => {
  window.location.replace(url);
};
