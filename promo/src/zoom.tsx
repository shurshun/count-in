import { useContext } from "react";
import { LangContext } from "./text";

// Fractional positions measured in the light screenshots, followed by lens magnification.
export const useFocusPoints = (): [number, number, number][] => {
  const lang = useContext(LangContext);
  return [
    [0.5, 0.5, 1],
    [0.456, 0.128, 2.6],   // tempo track
    [0.449, 0.168, 3],     // first downbeat
    lang === "ru" ? [0.421, 0.430, 2.4] : [0.368, 0.450, 2.4], // Guitar Pro import
    [0.423, 0.654, 2.6],   // count-in pattern
    [0.350, 0.870, 2.8],   // hi-hat in pauses
    [0.699, 0.617, 2.8],   // mute guitar
    [0.708, 0.515, 3],     // speed
    [0.699, 0.671, 2.8],   // mute vocals
    [0.5, 0.5, 1],
  ];
};
