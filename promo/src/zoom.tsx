import { useContext } from "react";
import { LangContext } from "./text";

// Fractional positions measured in the light screenshots, followed by lens magnification.
export const useFocusPoints = (): [number, number, number][] => {
  const lang = useContext(LangContext);
  return [
    [0.5, 0.5, 1],
    [0.458, 0.170, 2.6],   // tempo track
    [0.449, 0.211, 3],     // first downbeat
    [lang === "ru" ? 0.382 : 0.332, 0.115, 2.4], // Guitar Pro import
    [0.423, 0.626, 2.6],   // count-in pattern
    [0.350, 0.864, 2.8],   // hi-hat in pauses
    [0.697, 0.591, 2.8],   // mute guitar
    [0.663, 0.487, 3],     // speed
    [0.697, 0.649, 2.8],   // mute vocals
    [0.5, 0.5, 1],
  ];
};
